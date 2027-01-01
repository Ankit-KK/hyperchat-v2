"""PAY-15 (D17) stage 6a-2: the read-only accounting verifier for migration 0034's data (plan revision 10).

One REPEATABLE READ READ ONLY transaction as hyperchat_readonly, SELECT statements only: no DML, DDL, temporary
tables, SECURITY DEFINER calls or advisory locks (STOP-2). It checks I1-I15 (incl. Erratum 1's I3-O and live-bucket
I6), the I12 agreement rules with their audited exceptions and the I12-H historical derivation, and classifies every
V2 donation with accounting relevance (§4-§8). The report is canonical JSON with a SHA-256 digest; its status maps to
the D-7 exit codes clean 0 / violation 1 / refused 2 / attention 3 through the closed class table SEVERITY (§9.1).

0034's data cannot prove a transition's commit time (L-2 / L-2b: event timestamps are transaction starts), so this
verifier NEVER asserts a missed evaluation or an overdue 24 h reconciliation (C-IR2): those deadlines are reported as
attention (boundary_uncertain / deadline_uncertain). Reconciliation is decided by the state observed under the state
lock (ev.state = 'active') with the fingerprint and I12, never by evaluated_at (C-IR5). Nothing here reads a 0035
object (receipts, observations, epochs): 6a-2 runs unchanged on a 0034 database.
"""

import hashlib
import itertools
import json
import math
import re
import sys
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row

from app.payments import accounting, figures, stripe_integrity
from app.public.pricing import EXCHANGE_RATES_TO_INR

# 6a-3.0: the current-state replica ranks Stripe evidence by Stripe's lattice (Stripe reversals stage A)
# 6a-2.16: each finding carries its severity and rank; REF_FORMAT ends at \Z
# 6a-3.1: one more designed membership from 0114 on, and everything its role holds (owner decision Q-87)
VERIFIER_VERSION = "6a-3.1"
EXPECTED_HEAD = "0034"  # the base the I10 pins below describe; EXPECTED_HEADS is derived from HEAD_DELTAS
MIN_SERVER = 150000
READONLY_ROLE = "hyperchat_readonly"

MARGIN = timedelta(minutes=5)       # D-15 (approved 2026-11-15): legacy timing margin M, 0034 rows only
MISS_AFTER = timedelta(minutes=10)  # an uncovered origin while active
WINDOW = timedelta(hours=24)        # D-9: the backlog reconciliation window
R_MAX = Decimal("0.0005")           # A-CLK maximum clock slew, 500 ppm (C-IR7)

EXIT_CODES = {"clean": 0, "violation": 1, "refused": 2, "attention": 3}  # D-7 (approved 2026-11-15)

# §9.1, the 6a-2 rows: every class literal this module emits, exactly once. An unknown class -> refused.
SEVERITY = {
    "structural": "violation",
    "audit_integrity": "violation",
    "missed_evaluation": "violation",
    "overdue_reconciliation": "violation",
    "stale_hold": "violation",
    "indeterminate": "violation",
    "pending_reconciliation": "attention",
    "awaiting_reconciliation": "attention",
    "in_flight": "attention",
    "boundary_uncertain": "attention",
    "deadline_uncertain": "attention",
    "historical_ambiguous": "attention",
    "legacy_uncertain": "attention",
    "unscoped_unused_run": "attention",
    "excluded_bucket_net_credit": "attention",
    "deleted_creator_with_accounting_history": "attention",
    "evidence_attribution": "attention",        # I16 (revision 7 §2.3)
    "refund_snapshot_mismatch": "attention",    # I17 (revision 7 §2.4)
    "alert_gap": "attention",                   # I21 (0088): an evidence fact without its reversal alert
    "processed": "processed",
}
RANK = {"processed": 0, "record": 0, "attention": 1, "violation": 2}
STATUS_OF = {0: "clean", 1: "attention", 2: "violation"}

ACCOUNTING_CAUSES = ("evaluation", "hold", "resolved", "manual", "activation", "revert")
HOLD_CODES = frozenset(accounting.HOLDS + (accounting.DISPUTE_MODE_HOLD,))
FLAG_CODES = frozenset({"F-BOTH", "F-OPEN"})
RUN_COMMAND = {"activation": "reconcile", "revert": "revert", "keep": "resolve-keep", "apply": "resolve-apply",
               "both": "resolve-both"}  # 0085 (W4 C): OD-11 (a)
BOTH_HOLD = "H-BOTH"


def _is_resolve_both(h) -> bool:
    """0085's resolve-both history row: manual, no evidence references, releasing H-BOTH (a keep releases
    H-DISPUTE-MODE)."""
    return h["cause"] == "manual" and h["evidence_refs"] is None and h["hold_before"] == BOTH_HOLD
RUNTIME_ROLES = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
                 "hyperchat_readonly")

LIMITATIONS = (
    "L-1: a missed evaluation later covered by another evaluation leaves no trace in 0034's data (not detected).",
    "L-2: a transition recorded in a long transaction carries its start time (created_at), not its lock time.",
    "L-2b: a transition's commit time is unbounded on 0034 data; missed and overdue deadlines are never asserted.",
    "D5-1: evidence commit order cannot be reconstructed from 0034's data (random uuid ids; recorded_at is a "
    "transaction start), so the evidence state any accounting row or keep saw is unknown.",
    "D5-2: an I12-H exact result proves arithmetic consistency of the stored amount with its refs under the S2 "
    "rules, not that the evidence state existed when the row was written; a false historical pass is possible.",
    "D5-3: some self-consistent forged historical attribution can remain undetected by I12-H; I4 and I12 may catch "
    "such tampering but do not guarantee it.",
    "D5-4: no 0034 keep acknowledgement can be proven (A1): it never grants an exception, and migration 0035 cannot "
    "retroactively prove it.",
    "D5-5: the evidence enumeration is bounded (12 events per ref, 4096 states); beyond it the result is uncertain, "
    "never exact and never forged.",
    "L-3: 0032- and 0034-written evaluation / hold / resolved rows are indistinguishable; a mode-impossible row stays "
    "structural (with provenance), and no transaction-id / xmin signal is used.",
    "L-4: run expiry is judged at the transaction start; a later use within a long transaction is undetectable on "
    "0034.",
    "L-5: an unchanged / acknowledged reconciliation writes no history but refreshes evaluation metadata, so a run "
    "used only that way appears unused.",
    "L-6: money is compared only within one of the producer's eight two-decimal currencies, never converted; equal "
    "integers wrongly scaled by the provider are not detectable; other currencies are reported, never compared.",
    "L-7: a continuous I18 chain cannot prove that no complete cycle was removed, and the frozen -> off financial "
    "prerequisite is not checked historically.",
    "L-8: historical eligibility uses the donation's current provider_payment_id and currency; an owner-level change "
    "to them is outside the proof.",
    "L-9: cross-account evidence cannot be produced through the 0029 constraints; account_mismatch is reachable only "
    "through corruption.",
    "L-10: snapshot_regression is conservative: any comparable value at a strictly earlier provider time above one "
    "at a strictly later time blocks, even where the true sequence may have been monotonic (fails closed).",
    "I16-I17: I16 / I17 cannot be cleared by verify-adjacent tools; they may block the write gates until a "
    "separately approved "
    "resolution path exists.",
    "INSTALL: the database owner is enforced (database_owner); approved administrators come from the external "
    "allow-list whose SHA-256 is reported; Windows file permissions are best effort.",
    "RUNTIME: the run ends by the deadline plus one bounded statement or batch, one checkpoint interval, one "
    "non-interruptible operation over ceiling-bounded input and cleanup latency; measured, not a hard real-time "
    "guarantee. Report publication is outside the deadline.",
)
NOT_ATTESTED = ("the 6a-3 second report-only reconcile plans zero changes (plan §4.3)",)
STATES = ("off", "active", "frozen")
MODES = ("hold", "apply")
LEGAL_STATE_PAIRS = frozenset({("off", "active"), ("active", "frozen"), ("frozen", "active"), ("frozen", "off")})
GATE_KEYS = ("reconcile_precondition", "recovery_precondition", "activation_verification_ready",
             "activation_complete")

# md5(prosrc) of the 0034 head (the writer rule, the core and its guards): any drift is structural.
FUNCTION_PINS = {
    "donation_accounting_apply": "5193c012c6ae5531d75200b5b60e8f2f",
    "donation_accounting_core": "b1ff631bb77a2cae673d937fc706529f",
    "donation_credit_events_guard": "2e3114a00f2445b0d6fabab4c54ceac3",
    "donations_credit_delete_guard": "4ff30aea4df651a5aa6c62489f58b627",
    "donations_credit_writer": "f9402b6992a826412119ccaf2de53e2e",
    "donations_protect_history_columns": "b77b98e433360b1623936664fe7281df",
    "payment_accounting_append_only": "34b93ed672f22d783ab60e9108875062",
    "payment_accounting_apply_evaluation": "89567f946979bc6a9ce2563085cb3df0",
    "payment_accounting_keep": "e7ee9329c0284b9e473ac93461873e4e",
    "payment_accounting_lock_state": "f05a3d53a49cf64e2431680683308318",
    "payment_accounting_open_run": "085e5844b4da9a2a719d1e1a5b553cbe",
    "payment_accounting_reconcile": "ccd258cffc4a9efa27f8b318a493c644",
    "payment_accounting_revert": "c14ab1cd3f9181670cbbf9b34c82e9d8",
    "payment_accounting_set_state": "168bbcbe25cb0a5fcc6f15bfd720dde1",
    "payment_accounting_state_guard": "d248d1851c140236c3035244075d191f",
    "payment_evidence_fp": "5b2e29e7a92e9074a40ea9559791b5d1",
    "payment_evidence_guard": "c3612b809be594eec6a03f210ca2aee2",
    # §6A I3 / I4 (OD-5, A5a-R2): the two bodies that were SKIPPED_COMPARISONS until Phase 2B pinned them
    "set_updated_at": "a09aad262b073272ea783771aa8e40de",
    "donations_require_eligible_creator": "dd4165dcb779d3f952d4b66796ea561a",
}
PIN_ROWS = {"set_updated_at": "I3", "donations_require_eligible_creator": "I4"}  # compared only while that row is active
DEFINER_FUNCTIONS = ("donation_accounting_apply", "donation_accounting_core", "donations_credit_writer",
                     "payment_accounting_apply_evaluation", "payment_accounting_keep", "payment_accounting_lock_state",
                     "payment_accounting_open_run", "payment_accounting_reconcile", "payment_accounting_revert",
                     "payment_accounting_set_state", "payment_evidence_fp")
APP_EXECUTE = {"donation_accounting_apply", "payment_accounting_lock_state"}  # hyperchat_app only; nobody else
NO_RUNTIME_WRITES = ("donation_credit_events", "donation_reversals", "donation_accounting_evaluations",
                     "payment_accounting_state", "payment_accounting_events", "payment_accounting_runs",
                     "streamer_donator_totals")
APPEND_ONLY_EVIDENCE = ("payment_integrity_events", "payment_webhook_events")  # app INSERT only


class Refused(Exception):
    """Verification cannot be performed safely: no invariant output, every gate false."""


@dataclass(frozen=True)
class Finding:
    invariant: str
    cls: str
    entity_kind: str
    entity_id: str
    detail: dict = field(default_factory=dict, compare=False)

    def as_dict(self) -> dict:
        # severity and rank let a host script compare only rank >= 1 findings without importing this module
        return {"invariant": self.invariant, "class": self.cls, "entity_kind": self.entity_kind,
                "entity_id": self.entity_id, "detail": self.detail, "severity": SEVERITY[self.cls],
                "rank": RANK[SEVERITY[self.cls]]}


# ── the SQL (every statement a SELECT / WITH; checked by _select) ─────────────────────────────────────────────────

FIRST = """SELECT transaction_timestamp() AS t_v, clock_timestamp() AS c_v, pg_current_snapshot()::text AS snapshot,
    current_setting('transaction_isolation') AS isolation, current_setting('transaction_read_only') AS read_only,
    session_user::text AS session_user, current_user::text AS current_user, current_database()::text AS database,
    current_setting('server_version_num')::int AS server_version_num,
    (SELECT string_agg(version_num, ',') FROM public.alembic_version) AS head"""

# the repository's V2 checkout provenance, verbatim (repository.V2_PROVENANCE; 0032 checks the same)
V2_PROVENANCE = ("d.legacy_source_table IS NULL AND d.payment_account IS NOT NULL "
                 "AND d.provider_order_id IS NOT NULL")
WRITER_TARGET = """(CASE WHEN d.payment_status = 'success' AND d.moderation_status IN ('approved', 'auto_approved')
    THEN COALESCE(d.creditable_inr, d.amount_inr)
         - CASE WHEN COALESCE(dr.applied_reversed_paise, 0) > 0
                THEN floor(COALESCE(d.creditable_inr, d.amount_inr) * 100 * dr.applied_reversed_paise
                           / ((d.amount * 100)::bigint)) / 100 ELSE 0 END
    ELSE 0 END)::numeric(12,2)"""  # 0032's donations_credit_writer target, verbatim arithmetic

DONATIONS = f"""SELECT d.id::text AS id, d.streamer_id::text AS streamer_id, lower(d.donor_name) AS name_lower,
    d.amount, d.amount_inr, d.creditable_inr, d.credited_inr, d.currency::text AS currency, d.payment_status,
    d.moderation_status, d.provider_payment_id, d.legacy_source_table, d.payment_account, d.provider_order_id,
    ({V2_PROVENANCE}) AS v2, {WRITER_TARGET} AS writer_target, {figures.REVERSED_INR} AS reversed_inr_sql
    FROM public.donations d {figures.REVERSAL_JOIN}"""
STREAMERS = "SELECT id::text AS id FROM public.streamers"
TOTALS = ("SELECT streamer_id::text AS streamer_id, donator_name_lower, total_amount "
          "FROM public.streamer_donator_totals")
HISTORY = """SELECT id, donation_id::text AS donation_id, streamer_id::text AS streamer_id, donator_name_lower, cause,
    credited_before, credited_after, delta_inr, delta_count, total_after, created_at, reversed_before_paise,
    reversed_after_paise, hold_before, hold_after, evidence_refs, txid, run_id
    FROM public.donation_credit_events ORDER BY id"""
REVERSALS = ("SELECT donation_id::text AS donation_id, captured_paise, applied_reversed_paise AS applied, hold, flags "
             "FROM public.donation_reversals")
CURRENT = """SELECT kind, provider_ref, provider_payment_id, donation_id::text AS donation_id, match_type, phase, status,
    amount_paise, currency, amount_deducted_paise, conflicting FROM public.payment_integrity_current
    WHERE donation_id IS NOT NULL"""
# 9159: `CURRENT` decides about money, this is the provider's own word: the cut replays it, outcome_of() the rest
PROVIDER_CURRENT = CURRENT.replace("payment_integrity_current", "payment_provider_current")
CASE_REPORTS = """SELECT r.id::text AS id, r.donation_id::text AS donation_id, r.dispute_ref, r.payment_id, r.phase,
    r.statement, r.amount_paise, r.currency, r.deducted_paise, r.provider_at, r.recorded_at, a.id::text AS answer_id,
    a.answer, a.recorded_at AS answered_at, w.ended_at,
    a.answer = 'confirmed' AND p.outside IS TRUE AS outside,
    CASE WHEN a.answer = 'confirmed' THEN p.outside_at END AS outside_at
    FROM public.provider_case_reports r LEFT JOIN public.provider_case_answers a ON a.report_id = r.id
    LEFT JOIN public.provider_case_ends w ON w.answer_id = a.id
    LEFT JOIN public.provider_case_proofs p ON p.answer_id = a.id ORDER BY r.recorded_at, r.id"""
EVIDENCE = ("SELECT donation_id::text AS donation_id, provider_ref, kind, recorded_at "
            "FROM public.payment_integrity_events WHERE donation_id IS NOT NULL")
# revision 7: every evidence event, attributed or not (I12-H raw counts and eligibility, I16, I17)
# Stripe reversals stage A: the provider and Stripe's raw status, read through to_jsonb so the same statement runs on
# every registered head (before stage A the columns do not exist: every row is Razorpay's)
_PROVIDER = ("coalesce(to_jsonb(e) ->> 'provider', 'razorpay') AS provider, "
             "to_jsonb(e) ->> 'provider_status' AS provider_status, ")
ALL_EVENTS = ("SELECT e.id::text AS id, e.kind, e.provider_ref, e.provider_payment_id, " + _PROVIDER +
              "e.donation_id::text AS donation_id, "
              "e.account, e.match_type, e.phase, e.status, e.amount_paise, e.currency, e.amount_deducted_paise, "
              "e.payment_amount_refunded_paise AS snapshot, e.provider_event_at, e.received_at, e.recorded_at "
              "FROM public.payment_integrity_events e ORDER BY e.provider_ref, e.id")
# 0085 (W4 C): unresolved Stripe charge.refunded snapshots, compared by I17 (read at 0085+ only)
STRIPE_SNAPSHOTS = ("SELECT sn.id::text AS id, 'stripe' AS account, sn.provider_payment_id, "
                    "sn.amount_refunded AS snapshot, sn.currency, sn.provider_event_at "
                    "FROM public.stripe_charge_snapshots sn "
                    # an owner-resolved snapshot is left out, as the payout block leaves it out (0084's resolutions);
                    # only that snapshot: a later unresolved one is compared again
                    "WHERE NOT EXISTS (SELECT 1 FROM public.payment_evidence_mismatch_resolutions mr "
                    "WHERE mr.webhook_event_id = sn.webhook_event_id) ORDER BY sn.id")
# 0088 (W4 follow-up, I20-I22): the payout-blocks view, the reversal-alert gaps and the pending-adoption gaps
BLOCKS_VIEW = ("SELECT donation_id::text AS donation_id, reason, amount_at_risk_paise AS amount "
               "FROM public.payment_payout_blocks ORDER BY 1, 2, 3")
_ALERT_WINDOW = ("> pg_catalog.now() - interval '7 days' + interval '10 minutes'")  # 0084's LOOKBACK, with a margin
ALERT_GAPS = (
    "SELECT 'payment_dispute_opened' AS kind, c.provider_ref AS ref, c.donation_id::text AS donation_id "
    "FROM public.payment_integrity_current c WHERE c.kind = 'dispute' "
    f"AND c.received_at {_ALERT_WINDOW} AND c.received_at < pg_catalog.now() - interval '1 hour' "
    "AND EXISTS (SELECT 1 FROM public.payment_integrity_events w WHERE w.provider_ref = c.provider_ref "
    "AND w.provider = 'stripe') AND NOT EXISTS (SELECT 1 FROM public.system_alerts a "
    "WHERE a.context ->> 'kind' = 'payment_dispute_opened' AND a.context ->> 'key' = c.provider_ref) "
    "UNION ALL "
    "SELECT 'payment_dispute_closed', c.provider_ref, c.donation_id::text "
    "FROM public.payment_integrity_current c WHERE c.kind = 'dispute' AND c.status = 'lost' "
    f"AND c.received_at {_ALERT_WINDOW} AND c.received_at < pg_catalog.now() - interval '1 hour' "
    "AND EXISTS (SELECT 1 FROM public.payment_integrity_events w WHERE w.provider_ref = c.provider_ref "
    "AND w.provider = 'stripe') AND NOT EXISTS (SELECT 1 FROM public.system_alerts a "
    "WHERE a.context ->> 'kind' = 'payment_dispute_closed' AND a.context ->> 'key' = c.provider_ref || ':lost') "
    "UNION ALL "
    "SELECT 'payment_evidence_unattributed', p.webhook_event_id::text, NULL "
    "FROM public.payment_integrity_pending p "
    f"WHERE p.received_at {_ALERT_WINDOW} AND p.received_at < pg_catalog.now() - interval '75 minutes' "
    "AND NOT EXISTS (SELECT 1 FROM public.payment_integrity_events e WHERE e.webhook_event_id = p.webhook_event_id) "
    "AND NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = "
    "'payment_evidence_unattributed' AND a.context ->> 'key' = p.webhook_event_id::text) "
    "ORDER BY 1, 2")
RECONCILER_FINDINGS = ("SELECT f.kind, f.provider_ref, f.provider_payment_id, f.provider_status, f.amount, f.currency, "
                       "to_jsonb(f) ->> 'phase' AS phase, "  # 0157; absent (NULL) before it
                       "EXISTS (SELECT 1 FROM "
                       "public.stripe_reconciler_resolutions r WHERE r.finding_id = f.id) AS resolved "
                       "FROM public.stripe_reconciler_findings f ORDER BY f.id")
# 0153 (Q92-G6): what Stripe showed at its latest listing of each refund and dispute
RECONCILER_LAST_SEEN = ("SELECT s.provider_ref, s.provider_status, s.amount, s.currency, "
                        "to_jsonb(s) ->> 'phase' AS phase, (to_jsonb(s) ->> 'deducted')::bigint AS deducted, s.seen_at "
                        "FROM public.stripe_reconciler_last_seen s ORDER BY s.provider_ref")
ADOPTION_GAPS = ("SELECT p.webhook_event_id::text AS webhook_event_id, p.provider_payment_id, d.id::text AS donation_id "
                 "FROM public.payment_integrity_pending p JOIN public.donations d "
                 "ON d.provider_payment_id = p.provider_payment_id AND d.payment_provider = 'stripe' "
                 "AND d.payment_status = 'success' "
                 "WHERE NOT EXISTS (SELECT 1 FROM public.payment_integrity_events e "
                 "WHERE e.webhook_event_id = p.webhook_event_id) ORDER BY 1")
EVALUATIONS = ("SELECT donation_id::text AS donation_id, evidence_fp, evaluated_at, state, dispute_mode, outcome, "
               "ack_fp, ack_run FROM public.donation_accounting_evaluations")
STATE = ("SELECT state, dispute_mode, to_jsonb(s) ->> 'stripe_dispute_mode' AS stripe_dispute_mode "
         "FROM public.payment_accounting_state s")
EVENTS = ("SELECT id, from_state, to_state, from_mode, to_mode, created_at, "
          "COALESCE(to_jsonb(e) ->> 'from_stripe_mode', 'hold') AS from_stripe_mode, "
          "COALESCE(to_jsonb(e) ->> 'to_stripe_mode', 'hold') AS to_stripe_mode "
          "FROM public.payment_accounting_events e ORDER BY id")
RUNS = "SELECT id, command, scope, created_at FROM public.payment_accounting_runs ORDER BY id"

# the current-state ranking of migration 0029's view, at an evidence cut (recorded_at <= cut), for one donation's
# references. At cut = 'infinity' it must equal the view itself (checked: view_replica_mismatch).
_STRIPE_KNOWN_REFUND = "('pending', 'requires_action', 'succeeded', 'failed', 'canceled')"
_STRIPE_KNOWN_DISPUTE = ("('warning_needs_response', 'warning_under_review', 'warning_closed', 'prevented', "
                         "'needs_response', 'under_review', 'won', 'lost', 'appeal_needs_response', "
                         "'appeal_under_review')")
_RANKED = """WITH ranked AS (
        SELECT e.*, x.pv,
               CASE WHEN x.pv = 'stripe' AND NOT coalesce((e.kind = 'refund' AND x.pst IN """ + _STRIPE_KNOWN_REFUND + """)
                                                 OR (e.kind = 'dispute' AND x.pst IN """ + _STRIPE_KNOWN_DISPUTE + """),
                                                 false) THEN 4
                    WHEN x.pv = 'stripe' AND e.kind = 'refund' THEN 0
                    WHEN x.pv = 'stripe' THEN CASE WHEN e.status IN ('won', 'lost', 'closed') THEN 3
                                                   WHEN e.phase = 'pre_arbitration' THEN 2
                                                   WHEN e.phase = 'chargeback' THEN 1 ELSE 0 END
                    ELSE CASE e.phase WHEN 'arbitration' THEN 3 WHEN 'pre_arbitration' THEN 2 WHEN 'chargeback' THEN 1
                                      ELSE 0 END END AS phase_rank,
               CASE WHEN x.pv = 'stripe' AND e.kind = 'refund' THEN
                        CASE e.status WHEN 'pending' THEN 0 WHEN 'processed' THEN 1 ELSE 2 END
                    WHEN x.pv = 'stripe' THEN
                        CASE e.status WHEN 'action_required' THEN 0 WHEN 'under_review' THEN 1 ELSE 2 END
                    ELSE CASE e.status WHEN 'open' THEN 0 WHEN 'pending' THEN 0
                                       WHEN 'under_review' THEN 1 WHEN 'action_required' THEN 1 WHEN 'failed' THEN 1
                                       ELSE 2 END END AS status_rank
        FROM public.payment_integrity_events e
        CROSS JOIN LATERAL (SELECT coalesce(to_jsonb(e) ->> 'provider', 'razorpay') AS pv,
                                   to_jsonb(e) ->> 'provider_status' AS pst) x
        WHERE e.recorded_at <= %(cut)s
          AND e.provider_ref IN (SELECT x.provider_ref FROM public.payment_integrity_events x
                                 WHERE x.donation_id = %(d)s::uuid)
    ), ordered AS (
        SELECT r.*,
               row_number() OVER (PARTITION BY provider_ref ORDER BY phase_rank DESC, status_rank DESC,
                                  provider_event_at DESC NULLS LAST, received_at DESC, recorded_at DESC, id DESC) AS n,
               (min(status) OVER same_rank <> max(status) OVER same_rank
                OR (pv = 'stripe' AND (phase_rank = 4
                    OR min(coalesce(amount_paise, -1)) OVER same_rank <> max(coalesce(amount_paise, -1)) OVER same_rank
                    OR min(coalesce(currency, '')) OVER same_rank <> max(coalesce(currency, '')) OVER same_rank
                    OR min(coalesce(amount_deducted_paise, -1)) OVER same_rank
                       <> max(coalesce(amount_deducted_paise, -1)) OVER same_rank))) AS conflicting
        FROM ranked r
        WINDOW same_rank AS (PARTITION BY provider_ref, phase_rank, status_rank)
    ), cut_rows AS (
        SELECT kind, provider_ref, provider_payment_id, donation_id::text AS donation_id, match_type, phase, status,
               amount_paise, currency, amount_deducted_paise, conflicting
        FROM ordered WHERE n = 1 AND donation_id = %(d)s::uuid
    )"""
CUT_ROWS = _RANKED + " SELECT * FROM cut_rows ORDER BY provider_ref"
# Decision 5: evidence commit order is unknowable on 0034 (random uuid ids, recorded_at = transaction start), so a
# row or a keep may have seen any combination of each ref's append-only versions. The enumeration is bounded: over the
# bound a case is uncertain, never exact and never forged.
ENUMERATION_BOUND = 4096
MAX_REF_EVENTS = 12  # 2^12 subsets per ref
REF_EVENTS = ("SELECT e.id::text AS id, e.kind, e.provider_ref, e.provider_payment_id, " + _PROVIDER +
              "e.donation_id::text AS donation_id, e.match_type, e.phase, e.status, e.amount_paise, e.currency, "
              "e.amount_deducted_paise, e.provider_event_at, e.received_at, e.recorded_at "
              "FROM public.payment_integrity_events e WHERE e.provider_ref IN "
              "(SELECT x.provider_ref FROM public.payment_integrity_events x WHERE x.donation_id = %(d)s::uuid) "
              "ORDER BY e.provider_ref, e.id")
# 0034's payment_evidence_fp over candidate rows (D-1's FP_CUT with the rows supplied): typed as the 0029 columns
FP_SETS = """SELECT s.n, md5(ROW((SELECT x.provider_payment_id FROM public.donations x WHERE x.id = %(d)s::uuid),
        s.v->>'mode',
        (SELECT string_agg(ROW(c.provider_ref, c.kind, c.match_type, c.provider_payment_id, c.status, c.phase,
                               c.amount_paise, c.amount_deducted_paise, c.currency, c.conflicting)::text,
                           ',' ORDER BY c.provider_ref)
           FROM jsonb_to_recordset(s.v->'rows') AS c(provider_ref text, kind text, match_type text,
                provider_payment_id text, status text, phase text, amount_paise bigint, amount_deducted_paise bigint,
                currency text, conflicting boolean)))::text) AS fp
    FROM jsonb_array_elements(%(sets)s::jsonb) WITH ORDINALITY AS s(v, n) ORDER BY s.n"""
ROW_FIELDS = ("kind", "provider_ref", "provider_payment_id", "donation_id", "match_type", "phase", "status",
              "amount_paise", "currency", "amount_deducted_paise")
COUNTED = (("refund", "processed"), ("dispute", "lost"))
PHASE_RANK = {"arbitration": 3, "pre_arbitration": 2, "chargeback": 1}


def _status_rank(status) -> int:
    return 0 if status in ("open", "pending") else 1 if status in ("under_review", "action_required", "failed") else 2


STRIPE_KNOWN = {"refund": frozenset(stripe_integrity.REFUND_STATUS), "dispute": frozenset(stripe_integrity.DISPUTE_STATUS)}


def _ranks(e) -> tuple:
    """(phase rank, status rank) of one evidence event, as the view ranks it: 0029's for Razorpay; Stripe's lattice
    (stage A) for Stripe, an unknown Stripe status above everything (and conflicting: _stripe_conflict)."""
    if e.get("provider", "razorpay") != "stripe":
        return PHASE_RANK.get(e["phase"], 0), _status_rank(e["status"])
    kind, status = e["kind"], e["status"]
    if e.get("provider_status") not in STRIPE_KNOWN.get(kind, ()):
        phase = 4
    elif kind == "refund":
        phase = 0
    else:
        phase = 3 if status in ("won", "lost", "closed") else 2 if e["phase"] == "pre_arbitration" \
            else 1 if e["phase"] == "chargeback" else 0
    if kind == "refund":
        return phase, {"pending": 0, "processed": 1}.get(status, 2)
    return phase, {"action_required": 0, "under_review": 1}.get(status, 2)


def _rank_key(e) -> tuple:
    """The view's ranking: phase, status, provider_event_at DESC NULLS LAST, received_at, recorded_at, id (max wins)."""
    return (*_ranks(e), e["provider_event_at"] is not None, e["provider_event_at"], e["received_at"],
            e["recorded_at"], e["id"])


_STATED = ("provider_payment_id", "kind", "phase", "status", "provider_status", "amount_paise", "currency",
           "amount_deducted_paise")


def counted(events, each=iter) -> tuple[list, bool]:
    """0157 (payment_evidence_rows, replayed from its rule, not read): (the rows of one reference that take part in its
    current state, whether the reference is held). `events`: in the statements' order, the owner's records first; with
    none, every signed event counts, as before 0157. With one, the signed events the provider made after the latest
    record count; with none of those, that record alone. A signed event without a time, or in the record's own second,
    that says something else holds the reference: its order cannot be proven."""
    if not events or not events[0].get("owner_record"):
        return events, False
    last = max((e for e in each(events) if e.get("owner_record")),
               key=lambda e: (e["provider_event_at"], e["recorded_at"], e["id"]))
    signed = [e for e in each(events) if not e.get("owner_record")]
    after = [e for e in signed if e["provider_event_at"] and e["provider_event_at"] > last["provider_event_at"]]
    held = any(any(e.get(k) != last.get(k) for k in _STATED) for e in signed if e["provider_event_at"] is None
               or e["provider_event_at"] == last["provider_event_at"] and not after)
    return after or [last], held


OUTCOMES = {"dispute_won": "won", "dispute_lost_in_full": "lost"}


def outcome_of(row, reports, events, cut=None, each=iter) -> tuple[dict, str | None]:
    """9159 (payment_case_current and payment_integrity_current), replayed from its rule: the provider's row with what two
    people confirmed, and the payout reason of its own. `cut`: as it was then (None: now)."""
    by = lambda t: t is not None and (cut is None or t <= cut)  # noqa: E731
    asks = (row["kind"] == "dispute" and row["provider_ref"].startswith("disp_") and row["status"] == "closed"
            and not (row["phase"] == "retrieval" and row["amount_deducted_paise"] == 0))
    said = [r for r in each(reports) if by(r["recorded_at"])]
    confirmed = [r for r in each(said) if r["answer"] == "confirmed" and by(r["answered_at"])]
    if row["kind"] != "dispute" or not confirmed:
        return row, "dispute_outcome_unconfirmed" if asks else None
    k = max(each(confirmed), key=lambda r: (r["answered_at"], r["answer_id"]))
    outcome, rank = OUTCOMES[k["statement"]], lambda phase: PHASE_RANK.get(phase, 0)  # noqa: E731
    lost_before = any(r["id"] != k["id"] and OUTCOMES[r["statement"]] == "lost" for r in each(confirmed))
    events = [e for e in each(events) if by(e["recorded_at"])]
    counts = counted(events, each)[0]
    account = max(each(counts), key=_rank_key)["account"] if counts else None
    same = lambda e: (  # noqa: E731
        e.get("provider", "razorpay"), e["kind"], e["status"], e["phase"], e["account"], e["provider_payment_id"],
        e["donation_id"], e["amount_paise"], e["currency"], e["amount_deducted_paise"]) == (
        "razorpay", "dispute", "closed", k["phase"], account, k["payment_id"], k["donation_id"], k["amount_paise"],
        k["currency"], k["deducted_paise"])
    since = lambda e: e["provider_event_at"] is not None and e["provider_event_at"] >= k["provider_at"]  # noqa: E731
    stands = (not by(k["ended_at"]) and not (outcome == "won" and lost_before)
              and not any(r["phase"] == k["phase"] and r["recorded_at"] > k["recorded_at"] and not by(r["answered_at"])
                          for r in each(said))
              and row["status"] == "closed" and not row["conflicting"] and row["phase"] == k["phase"]
              and any(since(e) and same(e) for e in each(counts))
              and not any(e["provider_event_at"] is None or rank(e["phase"]) > rank(k["phase"]) for e in each(counts))
              and not any(since(e) and not same(e) for e in each(events)))
    secured = bool(k["outside"]) and (cut is None or by(k["outside_at"]))
    if stands and outcome == "lost":
        row = {**row, "status": "lost", "amount_deducted_paise": row["amount_paise"]}
    elif stands and secured:
        row = {**row, "status": outcome}
    elif not stands and (rank(row["phase"]) <= rank(k["phase"]) and (
            row["status"] != outcome or (row["status"] == "won" and lost_before)
            or (row["status"] == "lost" and row["amount_deducted_paise"] != k["amount_paise"]))
            if row["status"] in ("won", "lost") else outcome == "lost" or lost_before):
        row = {**row, "conflicting": True}  # it no longer counts, but no money comes back by a lapse
    return row, (None if secured else "dispute_outcome_unsecured") if stands else \
        "dispute_outcome_unconfirmed" if asks else None


def outcome_states(states, reports) -> list:
    """Every row a reference could have had with its confirmations, in whatever order they and its events committed."""
    outcomes = {OUTCOMES[r["statement"]] for r in reports if r["answer"] == "confirmed"}
    out = {}
    for row in states:
        rows = [row]
        if row is not None and outcomes:
            rows.append({**row, "conflicting": True})
            if row["status"] == "closed":
                rows += [{**row, "status": o, **({"amount_deducted_paise": row["amount_paise"]} if o == "lost" else {})}
                         for o in outcomes]
        for r in rows:
            out.setdefault(None if r is None else tuple(sorted(r.items(), key=lambda kv: kv[0])), r)
    return list(out.values())


def _conflicting(group) -> bool:
    """The view's `conflicting` over one reference's top-ranked events (0029: two statuses; a Stripe reference also
    an unknown status or a disagreement on amount, currency or deduction)."""
    group = list(group)
    if len({e["status"] for e in group}) > 1:
        return True
    if not any(e.get("provider", "razorpay") == "stripe" for e in group):
        return False
    return (_ranks(group[0])[0] == 4 or any(len({e[f] for e in group}) > 1
                                           for f in ("amount_paise", "currency", "amount_deducted_paise")))


def ref_states(events, did, each=iter, limit: int | None = None) -> list | None:
    """Decision 5: every current row one ref could have had for donation `did` under some commit order: the ranked
    winner, with its conflicting flag, of any non-empty subset of its append-only events, or no row at all. None
    over the bound. `each` is the §2.7.3 checkpoint (one unit per subset and per member scanned, as it runs).
    `limit`: stop as soon as more than `limit` distinct states exist (the caller then knows the combination product
    is over the bound, and needs no further expansion)."""
    if len(events) > MAX_REF_EVENTS:
        return None
    out = {None: None}
    for k in range(1, len(events) + 1):
        for subset in each(itertools.combinations(events, k)):
            subset, held = counted(subset, each)
            w = max(each(subset), key=_rank_key)
            if w["donation_id"] != did:  # the view shows only this donation's rows
                continue
            top = _rank_key(w)[:2]
            group = [e for e in each(subset) if _rank_key(e)[:2] == top]
            row = {**{f: w[f] for f in ROW_FIELDS}, "conflicting": held or _conflicting(group)}
            out.setdefault(tuple(sorted(row.items(), key=lambda kv: kv[0])), row)
            if limit is not None and len(out) > limit:
                return [r for r in each(out.values())]  # provably over the bound: the rest is not needed
    return [r for r in each(out.values())]


EVIDENCE_CUTS = ("SELECT DISTINCT e.recorded_at FROM public.payment_integrity_events e WHERE e.provider_ref IN "
                 "(SELECT x.provider_ref FROM public.payment_integrity_events x WHERE x.donation_id = %(d)s::uuid) "
                 "ORDER BY 1")
# 0034's payment_evidence_fp, inline (D-1): the mode bound as text renders as the text column does
FP_CUT = _RANKED + """ SELECT md5(ROW((SELECT x.provider_payment_id FROM public.donations x WHERE x.id = %(d)s::uuid),
        %(mode)s::text,
        (SELECT string_agg(ROW(c.provider_ref, c.kind, c.match_type, c.provider_payment_id, c.status, c.phase,
                               c.amount_paise, c.amount_deducted_paise, c.currency, c.conflicting)::text,
                           ',' ORDER BY c.provider_ref) FROM cut_rows c))::text) AS fp"""
FP_NOW = """SELECT d.id::text AS id, md5(ROW((SELECT x.provider_payment_id FROM public.donations x WHERE x.id = d.id),
        %(mode)s::text,
        (SELECT string_agg(ROW(c.provider_ref, c.kind, c.match_type, c.provider_payment_id, c.status, c.phase,
                               c.amount_paise, c.amount_deducted_paise, c.currency, c.conflicting)::text,
                           ',' ORDER BY c.provider_ref)
           FROM public.payment_integrity_current c WHERE c.donation_id = d.id))::text) AS fp
    FROM public.donations d WHERE d.id = ANY(%(ids)s::uuid[])"""

# 0157 (Q92-G5): the same statements with the owner's records beside the signed events (payment_evidence_rows is not read:
# its counting rule is replayed, here in SQL at a cut and in counted() above). An owner's record is evidence the provider
# showed at shown_at, recorded then; it carries Stripe's raw status for Stripe only, as a signed event does.
_BOTH = """SELECT s0.id, s0.donation_id, s0.match_type, s0.account, s0.kind, s0.provider_ref, s0.provider_payment_id,
            s0.provider, s0.provider_status, s0.phase, s0.status, s0.amount_paise, s0.currency, s0.amount_deducted_paise,
            s0.payment_amount_refunded_paise, s0.provider_event_at, s0.received_at, s0.recorded_at, false AS owner_record
        FROM public.payment_integrity_events s0
        UNION ALL SELECT o0.id, o0.donation_id, 'payment', o0.account, o0.kind, o0.provider_ref, o0.provider_payment_id,
            o0.provider, CASE WHEN o0.provider = 'stripe' THEN o0.provider_status END, o0.phase, o0.status,
            o0.amount_paise, o0.currency, o0.amount_deducted_paise, NULL, o0.shown_at, o0.recorded_at, o0.recorded_at, true
        FROM public.payment_owner_reversal_records o0"""


def _with_owner(sql: str, count: int) -> str:
    """`sql` reading both sources; `count`: how many times it names the signed table (a changed statement fails here)."""
    out, n = re.subn(r"public\.payment_integrity_events( (?:e|x|w)\b)?", lambda m: f"({_BOTH})" + (m.group(1) or " e"), sql)
    assert n == count, n
    return out.replace("ORDER BY e.provider_ref, e.id", "ORDER BY e.provider_ref, e.owner_record DESC, e.id").replace(
        "e.provider_event_at, e.received_at, e.recorded_at ", "e.provider_event_at, e.received_at, e.recorded_at, "
        "e.owner_record ")


_SAID = "ROW({0}.provider_payment_id, {0}.kind, {0}.phase, {0}.status, {0}.provider_status, {0}.amount_paise, " \
        "{0}.currency, {0}.amount_deducted_paise)"
_COUNTED = """WITH at_cut AS (
        SELECT e.* FROM (""" + _BOTH + """) e WHERE e.recorded_at <= %(cut)s
          AND e.provider_ref IN (SELECT x.provider_ref FROM (""" + _BOTH + """) x WHERE x.donation_id = %(d)s::uuid)
    ), owner_last AS (
        SELECT DISTINCT ON (a.provider_ref) a.* FROM at_cut a WHERE a.owner_record
        ORDER BY a.provider_ref, a.provider_event_at DESC, a.recorded_at DESC, a.id DESC
    ), judged AS (
        SELECT a.*, l.id AS last_id, NOT a.owner_record AND l.id IS NOT NULL
                   AND coalesce(a.provider_event_at > l.provider_event_at, false) AS is_after,
               NOT a.owner_record AND l.id IS NOT NULL AND """ + _SAID.format("a") + " IS DISTINCT FROM " + \
    _SAID.format("l") + """ AS differs, a.provider_event_at = l.provider_event_at AS same_second
        FROM at_cut a LEFT JOIN owner_last l ON l.provider_ref = a.provider_ref
    ), ordering AS (
        SELECT j.*, bool_or(is_after) OVER (PARTITION BY provider_ref) AS superseded FROM judged j
    ), settled AS (
        SELECT g.*, bool_or(differs AND (provider_event_at IS NULL OR (same_second AND NOT superseded)))
                        OVER (PARTITION BY provider_ref) AS held,
               last_id IS NULL OR is_after OR (id = last_id AND NOT superseded) AS counts
        FROM ordering g
    ), ranked AS ("""


def _ranked_with_owner(sql: str) -> str:
    """A _RANKED statement over the rows that count, `conflicting` also for a held reference."""
    head, rest = sql.split("        FROM public.payment_integrity_events e\n", 1)
    lateral, tail = rest.split("        WHERE e.recorded_at <= %(cut)s\n", 1)
    tail = tail.split("%(d)s::uuid)\n", 1)[1]
    rule = "(min(status) OVER same_rank <> max(status) OVER same_rank"
    assert head.startswith("WITH ranked AS (") and tail.count(rule) == 1
    return (_COUNTED + head[len("WITH ranked AS ("):] + "        FROM settled e\n" + lateral
            + "        WHERE e.counts\n" + tail.replace(rule, "(coalesce(held, false) OR " + rule[1:]))


WITH_OWNER = {  # the statement before 0157 -> from 0157
    EVIDENCE: _with_owner(EVIDENCE, 1), ALL_EVENTS: _with_owner(ALL_EVENTS, 1), REF_EVENTS: _with_owner(REF_EVENTS, 2),
    EVIDENCE_CUTS: _with_owner(EVIDENCE_CUTS, 2), CUT_ROWS: _ranked_with_owner(CUT_ROWS),
    FP_CUT: _ranked_with_owner(FP_CUT),
    # pending evidence is adopted into the signed table only: that arm keeps it
    ALERT_GAPS: ALERT_GAPS.replace("public.payment_integrity_events w ", f"({_BOTH}) w ")}

# I10 (revision 7 §5): names and logical identities only, never OIDs in the output
CAT_ROLES = """SELECT r.oid::bigint AS oid, r.rolname::text AS name, r.rolsuper AS super, r.rolinherit AS inherit,
    r.rolcreaterole AS createrole, r.rolcreatedb AS createdb, r.rolreplication AS replication,
    r.rolbypassrls AS bypassrls, r.rolcanlogin AS login FROM pg_catalog.pg_roles r ORDER BY r.rolname"""
CAT_MEMBERS_16 = """SELECT m.member::bigint AS member, m.roleid::bigint AS role, m.admin_option,
    m.inherit_option, m.set_option FROM pg_catalog.pg_auth_members m"""
CAT_MEMBERS_15 = """SELECT m.member::bigint AS member, m.roleid::bigint AS role, m.admin_option,
    NULL::boolean AS inherit_option, NULL::boolean AS set_option FROM pg_catalog.pg_auth_members m"""
CAT_DATABASE = """SELECT pg_catalog.pg_get_userbyid(d.datdba)::text AS owner FROM pg_catalog.pg_database d
    WHERE d.datname = current_database()"""
CAT_RELATIONS = """SELECT c.relname::text AS rel, c.relkind::text AS kind,
    pg_catalog.pg_get_userbyid(c.relowner)::text AS owner, c.relrowsecurity AS rls, c.relforcerowsecurity AS force_rls,
    EXISTS (SELECT 1 FROM pg_catalog.pg_policy p WHERE p.polrelid = c.oid) AS policy
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = ANY(%(rels)s)"""
CAT_SCHEMA = """SELECT pg_catalog.pg_get_userbyid(n.nspowner)::text AS owner FROM pg_catalog.pg_namespace n
    WHERE n.nspname = 'public'"""
CAT_TABLE_RIGHTS = """WITH principals AS (SELECT r.rolname::text AS name FROM pg_catalog.pg_roles r
                    UNION ALL SELECT 'public')
    SELECT p.name AS role, c.relname::text AS rel, priv
    FROM principals p CROSS JOIN pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN unnest(ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER']) AS priv
    WHERE n.nspname = 'public' AND c.relname = ANY(%(rels)s) AND has_table_privilege(p.name, c.oid, priv)"""
# U-5 (A5b): PostgreSQL 17 adds the MAINTAIN table privilege; the effective-rights question must include it there.
CAT_TABLE_RIGHTS_17 = """WITH principals AS (SELECT r.rolname::text AS name FROM pg_catalog.pg_roles r
                    UNION ALL SELECT 'public')
    SELECT p.name AS role, c.relname::text AS rel, priv
    FROM principals p CROSS JOIN pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN unnest(ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER', 'MAINTAIN']) AS priv
    WHERE n.nspname = 'public' AND c.relname = ANY(%(rels)s) AND has_table_privilege(p.name, c.oid, priv)"""
CAT_COLUMN_RIGHTS = """WITH principals AS (SELECT r.rolname::text AS name FROM pg_catalog.pg_roles r
                    UNION ALL SELECT 'public')
    SELECT p.name AS role, c.relname::text AS rel, a.attname::text AS col, priv
    FROM principals p CROSS JOIN pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
    CROSS JOIN unnest(ARRAY['INSERT', 'UPDATE', 'REFERENCES']) AS priv
    WHERE n.nspname = 'public' AND c.relname = ANY(%(rels)s)
      AND has_column_privilege(p.name, c.oid, a.attnum, priv) AND NOT has_table_privilege(p.name, c.oid, priv)"""
CAT_FUNCTION_RIGHTS = """WITH principals AS (SELECT r.rolname::text AS name FROM pg_catalog.pg_roles r
                    UNION ALL SELECT 'public')
    SELECT p.name AS role, f.proname::text AS name, pg_catalog.pg_get_function_identity_arguments(f.oid)::text AS args
    FROM principals p CROSS JOIN pg_catalog.pg_proc f JOIN pg_catalog.pg_namespace n ON n.oid = f.pronamespace
    WHERE n.nspname = 'public' AND f.proname = ANY(%(names)s) AND has_function_privilege(p.name, f.oid, 'EXECUTE')"""
CAT_SCHEMA_CREATE = """WITH principals AS (SELECT r.rolname::text AS name FROM pg_catalog.pg_roles r
                    UNION ALL SELECT 'public')
    SELECT p.name AS role FROM principals p WHERE has_schema_privilege(p.name, 'public', 'CREATE')"""
CAT_FUNCTION_ACL = """SELECT p.proname::text AS name,
    pg_catalog.pg_get_function_identity_arguments(p.oid)::text AS args,
    CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(x.grantee)::text END AS grantee,
    x.privilege_type::text AS privilege, x.is_grantable AS grantable
    FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
    CROSS JOIN LATERAL aclexplode(COALESCE(p.proacl, acldefault('f', p.proowner))) x
    WHERE n.nspname = 'public' AND p.proname = ANY(%(names)s)"""
CAT_SCHEMA_ACL = """SELECT CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(x.grantee)::text END
    AS grantee, x.privilege_type::text AS privilege, x.is_grantable AS grantable
    FROM pg_catalog.pg_namespace n CROSS JOIN LATERAL aclexplode(COALESCE(n.nspacl, acldefault('n', n.nspowner))) x
    WHERE n.nspname = 'public'"""
CAT_TABLE_ACL = """SELECT c.relname::text AS rel,
    CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(x.grantee)::text END AS grantee,
    x.privilege_type::text AS privilege, x.is_grantable AS grantable
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN LATERAL aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) x
    WHERE n.nspname = 'public' AND c.relname = ANY(%(rels)s)"""
CAT_COLUMN_ACL = """SELECT c.relname::text AS rel, a.attname::text AS col,
    CASE WHEN x.grantee = 0 THEN 'PUBLIC' ELSE pg_catalog.pg_get_userbyid(x.grantee)::text END AS grantee,
    x.privilege_type::text AS privilege, x.is_grantable AS grantable
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
                                    AND a.attacl IS NOT NULL
    CROSS JOIN LATERAL aclexplode(a.attacl) x
    WHERE n.nspname = 'public' AND c.relname = ANY(%(rels)s)"""
CAT_TRIGGERS = """SELECT c.relname::text AS rel, t.tgname::text AS name, fn.nspname::text AS fn_schema,
    p.proname::text AS fn_name, pg_catalog.pg_get_function_identity_arguments(p.oid)::text AS fn_args,
    t.tgtype::int AS tgtype, t.tgenabled::text AS enabled, t.tgnargs::int AS tgnargs,
    encode(t.tgargs, 'hex') AS tgargs, t.tgdeferrable AS deferrable, t.tginitdeferred AS initdeferred,
    t.tgconstraint <> 0 AS is_constraint, t.tgqual IS NULL AS no_qual,
    ARRAY(SELECT a.attname::text FROM pg_catalog.pg_attribute a
           WHERE a.attrelid = t.tgrelid AND a.attnum = ANY (t.tgattr::int2[]) ORDER BY a.attnum) AS update_cols
    FROM pg_catalog.pg_trigger t
    JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_catalog.pg_proc p ON p.oid = t.tgfoid
    JOIN pg_catalog.pg_namespace fn ON fn.oid = p.pronamespace
    WHERE n.nspname = 'public' AND NOT t.tgisinternal AND c.relname = ANY(%(rels)s)"""
# 6a-2.11 (run-7): every rewrite rule on a scoped relation; only a view's own ON SELECT "_RETURN" is expected
CAT_RULES = """SELECT c.relname::text AS rel, c.relkind::text AS kind, r.rulename::text AS name,
    r.ev_type::text AS event,
    CASE WHEN r.rulename = '_RETURN' THEN pg_catalog.pg_get_viewdef(c.oid) END AS definition
    FROM pg_catalog.pg_rewrite r
    JOIN pg_catalog.pg_class c ON c.oid = r.ev_class
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relname = ANY(%(rels)s)"""
# 9159: the views whose text is pinned (spaces folded). The verifier reads the proof outside this database through this
# one, so a redefined view would be believed. (No other view's text is checked: the rules above only refuse redirects.)
VIEW_DEFINITIONS = {"provider_case_proofs": (
    "SELECT id AS answer_id, (public.recovery_is_outside(id) IS TRUE) AS outside, "
    "public.recovery_outside_at(id) AS outside_at FROM public.provider_case_answers a;")}
CAT_FUNCTIONS = """SELECT n.nspname::text AS schema, p.proname::text AS name,
    pg_catalog.pg_get_function_identity_arguments(p.oid)::text AS args,
    format_type(p.prorettype, NULL)::text AS returns, l.lanname::text AS lanname, p.prokind::text AS prokind,
    p.provolatile::text AS provolatile, p.proparallel::text AS proparallel, p.proisstrict AS proisstrict,
    p.proleakproof AS proleakproof, p.prosecdef AS prosecdef, p.proconfig::text[] AS proconfig,
    pg_catalog.pg_get_userbyid(p.proowner)::text AS owner, md5(p.prosrc) AS src, p.probin IS NULL AS no_bin
    FROM pg_catalog.pg_proc p
    JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
    JOIN pg_catalog.pg_language l ON l.oid = p.prolang
    WHERE n.nspname = 'public' AND p.proname = ANY(%(names)s)"""

# Q-87: everything a role is granted or owns in this database, whatever the schema (explicit entries, so PUBLIC's
# rights do not show). 'other' is any dependency the first branches do not name: a type, a sequence of another kind,
# default privileges, a large object, the database itself.
CAT_HOLDINGS = """WITH g AS (SELECT r.oid, r.rolname::text AS role FROM pg_catalog.pg_roles r
        WHERE r.rolname = ANY(%(roles)s))
    SELECT g.role, 'relation' AS kind, n.nspname || '.' || c.relname AS object, '' AS col,
        x.privilege_type::text AS privilege, x.is_grantable AS grantable
    FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN LATERAL aclexplode(c.relacl) x JOIN g ON g.oid = x.grantee
    UNION ALL SELECT g.role, 'column', n.nspname || '.' || c.relname, a.attname::text, x.privilege_type::text,
        x.is_grantable
    FROM pg_catalog.pg_attribute a JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
    CROSS JOIN LATERAL aclexplode(a.attacl) x JOIN g ON g.oid = x.grantee
    UNION ALL SELECT g.role, 'function', n.nspname || '.' || p.proname || '('
        || pg_catalog.pg_get_function_identity_arguments(p.oid) || ')', '', x.privilege_type::text, x.is_grantable
    FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
    CROSS JOIN LATERAL aclexplode(p.proacl) x JOIN g ON g.oid = x.grantee
    UNION ALL SELECT g.role, 'schema', n.nspname::text, '', x.privilege_type::text, x.is_grantable
    FROM pg_catalog.pg_namespace n CROSS JOIN LATERAL aclexplode(n.nspacl) x JOIN g ON g.oid = x.grantee
    UNION ALL SELECT g.role, 'function', n.nspname || '.' || p.proname || '('
        || pg_catalog.pg_get_function_identity_arguments(p.oid) || ')', '', 'OWNER', false
    FROM pg_catalog.pg_proc p JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace JOIN g ON g.oid = p.proowner
    UNION ALL SELECT g.role, 'other', coalesce(i.type || ' ' || i.identity, 'unknown'), '', d.deptype::text, false
    FROM pg_catalog.pg_shdepend d JOIN g ON g.oid = d.refobjid
    JOIN pg_catalog.pg_class r ON r.oid = d.refclassid AND r.relname = 'pg_authid'
    JOIN pg_catalog.pg_class k ON k.oid = d.classid
    CROSS JOIN LATERAL pg_catalog.pg_identify_object(d.classid, d.objid, d.objsubid) i
    WHERE d.dbid IN (0, (SELECT b.oid FROM pg_catalog.pg_database b WHERE b.datname = current_database()))
      AND NOT (d.deptype = 'a' AND k.relname IN ('pg_class', 'pg_proc', 'pg_namespace'))
      AND NOT (d.deptype = 'o' AND k.relname = 'pg_proc')"""


def _select(cur, sql: str, params=None) -> list[dict]:
    """Every data statement of the verifier goes through here: SELECT / WITH only (STOP-2)."""
    head = sql.lstrip().split(None, 1)[0].upper()
    if head not in ("SELECT", "WITH"):
        raise Refused(f"non-SELECT statement refused: {head}")
    if isinstance(cur, Session):  # verify(): the §2.7 protocol, deadline and ceilings
        return cur.select(sql, params)
    cur.execute(sql, params)
    return cur.fetchall()


# ── runtime (revision 7 §2.7): one monotonic deadline, the exact statement protocol, bounded reads ─────────────────
# PROVISIONAL ceilings (owner item 7): the values follow the §8 measurements and need owner approval
STATEMENT_CAP_MS = 120_000   # §2.7.3: min(120 000, remaining)
MIN_STATEMENT_MS = 50        # refuse before issuing below this (never statement_timeout = 0)
FETCH_BATCH = 5_000          # rows per FETCH of a named cursor
MAX_ROWS = 5_000_000         # rows fetched over the whole run
MAX_BYTES = 2_000_000_000    # approximate in-memory size of the fetched values over the whole run
MAX_WORK = 200_000_000       # CPU work units (enumeration steps, donations classified)
CHECKPOINT_EVERY = 1_024     # work units between deadline checks
PROTOCOL = tuple(re.compile(x) for x in (
    r"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY",
    r"SET LOCAL search_path = pg_catalog, pg_temp",
    r"SET LOCAL statement_timeout = '[1-9][0-9]{0,8}ms'",
    r"SET LOCAL lock_timeout = '5s'",
    r"SET LOCAL row_security = off",
    r"FETCH FORWARD [1-9][0-9]{0,8} FROM vfy_[1-9][0-9]{0,8}",
    r"CLOSE vfy_[1-9][0-9]{0,8}",
    r"ROLLBACK",
))
_DECLARE = re.compile(r"DECLARE (vfy_[1-9][0-9]{0,8}) NO SCROLL CURSOR WITHOUT HOLD FOR (.*)", re.S)


def statement_allowed(stmt: str) -> bool:
    """§2.7.2: an approved module-constant data query, a DECLARE wrapping a cursored constant, or one of the fixed
    protocol statements with validated integers and generated cursor names. Nothing else is ever issued."""
    if stmt in _APPROVED_SQL:
        return True
    m = _DECLARE.fullmatch(stmt)
    if m:
        return m.group(2) in _APPROVED_SQL  # every data query is read through a bounded cursor
    return any(x.fullmatch(stmt) for x in PROTOCOL)


class Budget:
    """§2.7.1 / §2.7.3: the whole-run monotonic deadline and the CPU work ceiling."""

    def __init__(self, max_seconds, clock=time.monotonic):
        if isinstance(max_seconds, bool) or not isinstance(max_seconds, (int, float)) \
                or not math.isfinite(max_seconds) or max_seconds <= 0:
            raise Refused("max_seconds must be a finite number > 0 (there is no production default)")
        self.clock = clock
        self.units = self.rows = self.bytes = 0  # actual: work done, rows and bytes retained (reported)
        self.deadline = clock() + max_seconds

    def remaining_ms(self) -> int:
        return math.floor((self.deadline - self.clock()) * 1000)

    def expired(self) -> bool:
        return self.clock() > self.deadline

    def work(self, n: int = 1):
        before, self.units = self.units, self.units + n
        if self.units > MAX_WORK:
            raise Refused("work ceiling exceeded")
        if before // CHECKPOINT_EVERY != self.units // CHECKPOINT_EVERY and self.expired():
            raise Refused("deadline exceeded")

    def check(self):
        """A checkpoint before / after a non-interruptible operation (a sort, a phase, serialization)."""
        if self.expired():
            raise Refused("deadline exceeded")

    def each(self, items):
        """§2.7.3: iterate `items`, charging one work unit per item AS it is produced, so the clock is checked at
        least every CHECKPOINT_EVERY items of actual progress (never a bulk charge before a scan)."""
        for x in items:
            self.work()
            yield x

    def collect(self, *iterables) -> set:
        """A set (union) built incrementally: one unit per item inserted, so no union or copy is eager."""
        out = set()
        for items in iterables:
            for x in self.each(items):
                out.add(x)
        return out

    def sort(self, items, key=None) -> list:
        """The accepted bounded atomic operation (§2.7.3): one sort of an already-built sized collection, its
        n log n comparisons charged (the work ceiling enforced) before it runs, the deadline checked immediately
        before and after it, so two such sorts never run back to back without a check."""
        n = len(items)
        self.work(n * max(1, n.bit_length()))
        self.check()
        out = sorted(items, key=key)
        self.check()
        return out


class _NoBudget:
    """Unit tests drive a Verifier without verify(): no deadline and no work ceiling (the report size still is)."""

    units = rows = bytes = 0

    def work(self, n: int = 1):
        pass

    def check(self):
        pass

    def each(self, items):
        return items

    def collect(self, *iterables) -> set:
        out = set()
        for items in iterables:
            out.update(items)
        return out

    def sort(self, items, key=None) -> list:
        return sorted(items, key=key)


def _each(items, tick):
    """Budget.each for a bare work callback (the pure I10 classifier)."""
    for x in items:
        tick()
        yield x


def _value_bytes(value, limit: int | None = None, budget=None) -> int:
    """The retained size of a value and of everything nested in it (sys.getsizeof of each distinct object: strings,
    bytes, numbers, lists, tuples, sets, dicts and their keys, so JSON / jsonb values and arrays are counted in
    full). Iterative, so no recursion limit applies; each object is counted once, so a cycle terminates; and it stops
    as soon as `limit` is exceeded, so its own work is bounded by the limit (a container's own size, which covers its
    element pointers, is counted before its elements are visited)."""
    total, seen, stack = 0, set(), [value]
    while stack:
        v = stack.pop()
        if id(v) in seen:
            continue
        seen.add(id(v))
        if budget is not None and len(seen) % CHECKPOINT_EVERY == 0:
            budget.check()  # a clock check during the walk itself; measuring is not counted as work
        total += sys.getsizeof(v)
        if limit is not None and total > limit:
            return total
        if isinstance(v, dict):
            stack.extend(v.keys())
            stack.extend(v.values())
        elif isinstance(v, (list, tuple, set, frozenset)):
            stack.extend(v)
    return total


class Session:
    """The only path to the server inside verify(): every statement is checked against the protocol, every data
    statement and FETCH gets min(120 s, remaining) and is refused below 50 ms, and every fetched row counts against
    the row and byte ceilings. Large parameterless reads use a named NO SCROLL cursor fetched in batches."""

    def __init__(self, cur, budget: Budget):
        self.cur, self.budget = cur, budget
        self.issued = self._cursors = 0  # a count, not a retained log (each DECLARE carries its full SQL)
        self._timeout_ms = None

    def _issue(self, stmt: str, params=None):
        if not statement_allowed(stmt):
            raise Refused("statement outside the approved protocol")
        self.issued += 1
        if params is None:
            self.cur.execute(stmt)
        else:
            self.cur.execute(stmt, params)

    def protocol(self, stmt: str):
        self._issue(stmt)

    def _cap(self):
        ms = self.budget.remaining_ms()
        if ms < MIN_STATEMENT_MS:
            raise Refused("deadline: less than 50 ms remain for the next statement")
        ms = min(STATEMENT_CAP_MS, ms)
        if ms != self._timeout_ms:
            self._issue(f"SET LOCAL statement_timeout = '{ms}ms'")
            self._timeout_ms = ms

    def _retain(self, batch: list, out: list):
        """Each row is counted (rows, nested bytes) before it is kept: a ceiling refuses before excess is retained."""
        b = self.budget
        for row in b.each(batch):
            b.rows += 1
            if b.rows > MAX_ROWS:
                raise Refused("row ceiling exceeded")
            b.bytes += _value_bytes(row, MAX_BYTES - b.bytes, b)
            if b.bytes > MAX_BYTES:
                raise Refused("byte ceiling exceeded")
            out.append(row)

    def select(self, sql: str, params=None) -> list:
        """Every data statement, parameterised or not: DECLARE a NO SCROLL cursor over the approved constant, FETCH
        at most FETCH_BATCH rows (never more than one row past the row ceiling), CLOSE."""
        if sql not in _APPROVED_SQL:
            raise Refused("data statement is not an approved module constant")
        self._cursors += 1
        name = f"vfy_{self._cursors}"
        self._cap()
        self._issue(f"DECLARE {name} NO SCROLL CURSOR WITHOUT HOLD FOR {sql}", params)
        out = []
        while True:
            n = min(FETCH_BATCH, MAX_ROWS - self.budget.rows + 1)
            self._cap()
            self._issue(f"FETCH FORWARD {n} FROM {name}")
            batch = self.cur.fetchall()
            self._retain(batch, out)
            if len(batch) < n:
                break
        self._issue(f"CLOSE {name}")  # cleanup: exempt from the 50 ms rule; an error path is closed by ROLLBACK
        return out


# ── helpers ───────────────────────────────────────────────────────────────────────────────────────────────────────

def _bucket_key(streamer_id: str, name_lower: str) -> str:
    """A bucket in reports: the creator id and a digest of the donor name (no personal data in the output)."""
    return f"{streamer_id}:{hashlib.sha256(name_lower.encode()).hexdigest()[:16]}"


def _paise(value) -> int:
    return 0 if value is None else int(value)


def window_class(elapsed: timedelta, commit_proven: bool) -> str:
    """The 24 h window (D-9) of a backlog item while active. `elapsed` is measured from a LOWER bound of the
    governing activation's commit (on 0034: its created_at) to an UPPER bound of now (C_v). pending only when that
    measurement is provably inside the window with the clock margin; overdue only with a proven commit (0035);
    everything else is deadline_uncertain (C-IR2 / C-IR7)."""
    # a clock off by at most r_max makes the true interval lie in [L / (1 + r), L / (1 - r)]: at least as strict
    # as L ± ε(L), so neither class is proven when the clock-error interval crosses the deadline
    seconds, window = Decimal(str(elapsed.total_seconds())), Decimal(str(WINDOW.total_seconds()))
    if seconds <= window * (1 - R_MAX):
        return "pending_reconciliation"
    if commit_proven and seconds > window * (1 + R_MAX):
        return "overdue_reconciliation"
    return "deadline_uncertain"


def active_class(elapsed: timedelta, commit_proven: bool) -> str:
    """An uncovered origin inside an active period (W1). Without a proven activation commit (0034, L-2b) a miss is
    never asserted: boundary_uncertain (C-IR2)."""
    if elapsed < MISS_AFTER:
        return "in_flight"
    return "missed_evaluation" if commit_proven else "boundary_uncertain"


# D-10 (plan rev. 3 §6, retained by rev. 10): the run-scope contract the 6a-3 CLI writes (enforced by 0035 later)
SCOPE_KEYS = {"donations": {"kind", "donations", "expires_at"},
              "creator": {"kind", "creator", "expires_at"},
              "all_v2": {"kind", "expires_at"},
              "recovery": {"kind", "donations", "verify_report_sha256", "expires_at"}}
SCOPE_MAX_LIFE = timedelta(hours=24)


def _uuid(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def parse_scope(scope, created_at: datetime, each=iter) -> tuple[str, dict | None]:
    """('unscoped', None) for {} or no "kind"; ('malformed', None) for any defect (not an object, an unknown kind or
    key, a missing key, wrong types, an invalid uuid, an empty or duplicated list, an expires_at that is missing,
    unparsable, before created_at or more than 24 h after it); else ('valid', {kind, donations, creator, expires})."""
    if not isinstance(scope, dict):
        return "malformed", None
    if "kind" not in scope:  # rev. 3 §6: "missing scope ({} or no kind)"
        return "unscoped", None
    kind = scope["kind"]
    # equal to set(scope) != SCOPE_KEYS[kind] (dict keys are unique), in constant work whatever the scope's size
    if kind not in SCOPE_KEYS or len(scope) != len(SCOPE_KEYS[kind]) or any(k not in scope for k in SCOPE_KEYS[kind]):
        return "malformed", None
    expires = scope["expires_at"]
    try:
        expires = datetime.fromisoformat(expires.replace("Z", "+00:00")) if isinstance(expires, str) else None
    except ValueError:
        expires = None
    if expires is None or expires.tzinfo is None or not created_at <= expires <= created_at + SCOPE_MAX_LIFE:
        return "malformed", None
    info = {"kind": kind, "donations": None, "creator": None, "expires": expires}
    if kind in ("donations", "recovery"):
        ids = scope["donations"]
        if not isinstance(ids, list) or not ids:
            return "malformed", None
        donations = set()  # one set, built as the ids are validated: each id normalized and hashed once
        for i in each(ids):  # each: the verifier's checkpoint over one scope's list
            u = _uuid(i)
            if u is None:
                return "malformed", None
            before = len(donations)
            donations.add(u)
            if len(donations) == before:  # a duplicate: the insertion did not grow the set
                return "malformed", None
        info["donations"] = donations
    if kind == "creator":
        info["creator"] = _uuid(scope["creator"])
        if info["creator"] is None:
            return "malformed", None
    if kind == "recovery" and not (isinstance(scope["verify_report_sha256"], str)
                                   and re.fullmatch(r"[0-9a-f]{64}", scope["verify_report_sha256"])):
        return "malformed", None
    return "valid", info


def scope_covers(info: dict, command: str, did: str, streamer_id: str | None, v2: bool, at: datetime) -> bool:
    """A valid scope covers a use of donation `did` at `at` (rev. 3 §6: listed / same creator / all V2 for
    reconcile only, never after expires_at)."""
    if at > info["expires"]:
        return False
    if info["kind"] in ("donations", "recovery"):
        return did in info["donations"]
    if info["kind"] == "creator":
        return streamer_id == info["creator"]
    return v2 and command == "reconcile"  # all_v2


def _norm(v):
    if isinstance(v, dict):
        return {str(k): _norm(x) for k, x in v.items()}
    if isinstance(v, (list, tuple, set, frozenset)):
        items = [_norm(x) for x in v]
        return sorted(items, key=lambda x: json.dumps(x, sort_keys=True)) if isinstance(v, (set, frozenset)) \
            else items
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, timedelta):
        return v.total_seconds()
    if isinstance(v, uuid.UUID):
        return str(v)
    return v


def canonical(obj) -> str:
    return json.dumps(_norm(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def canonical_stream(obj, limit: int, budget=None) -> tuple[int, str]:
    """The exact length and SHA-256 of canonical(obj), streamed chunk by chunk without building the string, refused
    as soon as the length exceeds `limit`. The one normalization copy (whose source the caller has bounded) is the
    accepted atomic step, with a deadline check before and after it; every chunk is then a checkpoint."""
    enc = json.JSONEncoder(sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    if budget is not None:
        budget.check()
    normalized = _norm(obj)
    if budget is not None:
        budget.check()
    total, digest = 0, hashlib.sha256()
    for chunk in enc.iterencode(normalized):
        total += len(chunk)
        if total > limit:
            raise Refused("report byte ceiling exceeded")
        digest.update(chunk.encode("ascii"))
        if budget is not None:
            budget.work()
    return total, digest.hexdigest()


def canonical_size(obj, limit: int, budget=None) -> int:
    """The exact length of canonical(obj), streamed (see canonical_stream)."""
    return canonical_stream(obj, limit, budget)[0]


def finish(report: dict) -> dict:
    body = {k: v for k, v in report.items() if k != "digest"}
    report["digest"] = hashlib.sha256(canonical(body).encode("ascii")).hexdigest()
    return report


def refused_report(reason: str, scope: dict | None = None) -> dict:
    return finish({"verifier": VERIFIER_VERSION, "status": "refused", "exit_code": EXIT_CODES["refused"],
                   "reason": reason, "scope": scope or {}, "findings": [], "counts": {},
                   "gates": dict.fromkeys(GATE_KEYS, False)})


# ── revision 7 §3.2 / §4.2: closed finding variants and the write-blocker predicate ──────────────────────────────────
REF_FORMAT = re.compile(r"^(disp|rfnd)_[A-Za-z0-9]{1,40}\Z")  # 0029's provider_ref CHECK; \Z refuses a trailing "\n"
# Stripe reversals stage A: Stripe's provider_ref CHECK (permissive: a prefix plus a generous charset, sandbox gate S-1)
STRIPE_REF_FORMAT = re.compile(r"^(re|pyr|du|dp)_[A-Za-z0-9_]{1,250}\Z")


def ref_format_ok(r) -> bool:
    """A well-formed evidence reference of either provider (the evidence CHECKs admit nothing else)."""
    return isinstance(r, str) and bool(REF_FORMAT.match(r) or STRIPE_REF_FORMAT.match(r))


PRODUCER_CURRENCIES = frozenset(EXCHANGE_RATES_TO_INR)        # integrity._refund_snapshot's two-decimal set
UNIT_STATUSES = frozenset({"comparable", "currency_unknown", "unsupported_currency", "currency_mismatch"})
VARIANT_CLASSES = frozenset({"historical_ambiguous", "evidence_attribution", "refund_snapshot_mismatch"})
RESERVED = frozenset({
    "enumeration", "chain", "basis", "bound", "events", "combinations", "ref", "refs", "run",
    "subject", "source_ids", "members", "snapshot_paise", "processed_paise", "pending_paise", "conditional",
    "conditional_match", "earlier_id", "earlier_paise", "earlier_at", "later_id", "later_paise", "later_at",
    "regressions", "payment", "account", "stored_donation", "versions", "refund_currency", "donation_currency"})
DIAGNOSTIC = frozenset({
    "donation", "stored", "modes_checked", "supporting_modes", "candidates", "max_impact_paise",
    "superseded_incomparable", "newer_unsnapshotted_events", "older_snapshot_paise", "older_snapshot_at",
    "snapshot_at", "kind", "status", "amount_paise", "deducted_paise", "currency", "detail_note",
    "hold", "applied_paise", "processed_refunds_paise", "unapplied_refunds_paise"})  # F-12: harmless diagnostics


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _eq(x):
    return lambda v: v == x


def _in(*xs):
    return lambda v: v in xs


def _int_gt(n):
    return lambda v: _is_int(v) and v > n


def _each_aware(fn):
    """Marks a domain / cond that takes the §2.7.3 checkpoint iterator (it scans a list of unbounded length)."""
    fn.uses_each = True
    return fn


def _ids(lo, hi=None):
    return _each_aware(lambda v, each=iter: (isinstance(v, list) and lo <= len(v) <= (hi or len(v))
                                             and all(isinstance(x, str) and _uuid(x) == x for x in each(v))))


_REF = ref_format_ok
_TEXT = lambda v: isinstance(v, str) and v != ""  # noqa: E731
_UUID1 = lambda v: isinstance(v, str) and _uuid(v) == v  # noqa: E731
_TS = lambda v: isinstance(v, datetime)  # noqa: E731
_BOOL = lambda v: isinstance(v, bool)  # noqa: E731
_BASIS = _in("mode", "evidence")
_CHAINS = _in("valid", "invalid")


_MEMBER_KEYS = frozenset({"id", "unit_status", "currency", "value"})


@_each_aware
def _members(v, each=iter) -> bool:
    # set(m) == _MEMBER_KEYS without building a set per member: same size and every expected key present
    return isinstance(v, list) and bool(v) and all(
        isinstance(m, dict) and len(m) == len(_MEMBER_KEYS) and all(k in m for k in _MEMBER_KEYS)
        and m["unit_status"] in UNIT_STATUSES for m in each(v))


def _same_multiset(a: list, b: list, each=iter) -> bool:
    """sorted(a) == sorted(b) as a checkpointed count instead of two sorts: equal lengths and equal multiplicities.
    An unhashable element (which sorted() could not order consistently either) is never equal: refused."""
    if len(a) != len(b):
        return False
    counts = {}
    try:
        for x in each(a):
            counts[x] = counts.get(x, 0) + 1
        for y in each(b):
            c = counts.get(y, 0)
            if c == 0:
                return False
            counts[y] = c - 1
    except TypeError:
        return False
    return True


@_each_aware
def _s2_cond(d, each=iter) -> bool:
    """V-S2: the members are exactly the source ids (as a multiset) and at least one member is not comparable."""
    return (_same_multiset([m["id"] for m in each(d["members"])], d["source_ids"], each)
            and any(m["unit_status"] != "comparable" for m in each(d["members"])))


@dataclass(frozen=True)
class Variant:
    name: str
    required: dict
    optional: dict = field(default_factory=dict)
    cond: object = None         # payload -> bool
    blockers: object = None     # (reason, payload) -> set of blocker codes
    cross_check: object = None  # (finding, findings, replicas) -> bool


def _s2_blockers(reason, d):
    return {"s2_over_bound"} | ({"chain_invalid"} if d["chain"] == "invalid" else set())


def replica_index(findings, each=iter) -> frozenset:
    """The donations with an I10 structural fp_replica_mismatch finding (V-A4's cross-check), built once."""
    return frozenset(g.entity_id for g in each(findings) if g.invariant == "I10" and g.cls == "structural"
                     and g.detail.get("problem") == "fp_replica_mismatch")


def _replica_found(f, findings, replicas=None) -> bool:
    if replicas is None:  # a caller without the prebuilt index (unit tests): build it here
        replicas = replica_index(findings)
    return f.detail.get("donation") in replicas


def _snapshot_totals(rule):
    return Variant("V-S" + rule[0], {"subject": _eq("snapshot"), "source_ids": _ids(1), "snapshot_paise": _is_int,
                                     "processed_paise": _is_int, "pending_paise": _is_int},
                   {"conditional": _BOOL}, cond=rule[1], blockers=lambda r, d: {"i17:" + r})


_H1 = Variant("V-H1", {"enumeration": _eq("complete"), "chain": _eq("valid"), "basis": _BASIS})
_H2 = Variant("V-H2", {"enumeration": _eq("complete"), "chain": _eq("invalid"), "basis": _BASIS},
              blockers=lambda r, d: {"chain_invalid"})
_H3 = Variant("V-H3", {"enumeration": _eq("over_bound"), "bound": _eq("ref_events"), "chain": _CHAINS,
                       "basis": _eq("evidence"), "ref": _REF, "events": _int_gt(12)}, blockers=_s2_blockers)
_H4 = Variant("V-H4", {"enumeration": _eq("over_bound"), "bound": _eq("combinations"), "chain": _CHAINS,
                       "basis": _eq("evidence"), "combinations": _int_gt(4096)}, blockers=_s2_blockers)
_A = {"run": _is_int}
_I = {"ref": _REF, "payment": _TEXT, "account": _TEXT, "source_ids": _ids(1)}
_R = {"subject": _eq("refund"), "ref": _REF, "source_ids": _ids(1, 1)}
_I17 = lambda r, d: {"i17:" + r}  # noqa: E731
VARIANTS = {
    ("I12-H", "historical_ambiguous", "mode_order"): (_H1, _H2),
    ("I12-H", "historical_ambiguous", "evidence_order"): (_H1, _H2),
    ("I12-H", "historical_ambiguous", "evidence_cut"): (_H1, _H2, _H3, _H4),
    ("I12", "historical_ambiguous", "ack_mode_order"): (
        Variant("V-A1", {"enumeration": _eq("complete"), "basis": _BASIS, **_A}),
        Variant("V-A2", {"enumeration": _eq("over_bound"), "bound": _eq("ref_events"), "ref": _REF,
                         "events": _int_gt(12), **_A}, {"basis": _BASIS}, blockers=lambda r, d: {"a1_over_bound"}),
        Variant("V-A3", {"enumeration": _eq("over_bound"), "bound": _eq("combinations"),
                         "combinations": _int_gt(4096), **_A}, {"basis": _BASIS},
                blockers=lambda r, d: {"a1_over_bound"}),
        Variant("V-A4", {"enumeration": _eq("replica_failed"), **_A}, {"basis": _BASIS},
                blockers=lambda r, d: {"a1_replica_failed"}, cross_check=_replica_found)),
    **{("I16", "evidence_attribution", r): (Variant("V-I1", _I, blockers=lambda r, d: {"i16:" + r}),)
       for r in ("unattributed", "account_mismatch")},
    ("I16", "evidence_attribution", "wrong_donation"): (
        Variant("V-I2", {**_I, "stored_donation": _UUID1},
                blockers=lambda r, d: {"i16:" + r},
                cross_check=lambda f, fs, replicas=None: f.detail["stored_donation"] != f.entity_id),),
    ("I16", "evidence_attribution", "ref_identity_conflict"): (
        Variant("V-I3", {**_I, "versions": lambda v: _is_int(v) and v >= 2}, blockers=lambda r, d: {"i16:" + r}),),
    ("I17", "refund_snapshot_mismatch", "snapshot_conflict"): (
        Variant("V-S1", {"subject": _eq("snapshot"), "source_ids": _ids(2)}, blockers=_I17),),
    ("I17", "refund_snapshot_mismatch", "snapshot_unit_conflict"): (
        Variant("V-S2", {"subject": _eq("snapshot"), "source_ids": _ids(1), "members": _members},
                cond=_s2_cond, blockers=_I17),),
    ("I17", "refund_snapshot_mismatch", "snapshot_regression"): (
        Variant("V-S3", {"subject": _eq("snapshot"), "source_ids": _ids(2, 2), "earlier_id": _UUID1, "earlier_at": _TS,
                         "later_id": _UUID1, "later_at": _TS,
                         "earlier_paise": _is_int, "later_paise": _is_int,
                         "regressions": lambda v: _is_int(v) and v >= 1},
                cond=lambda d: (d["source_ids"] == [d["earlier_id"], d["later_id"]]
                                and d["earlier_at"] < d["later_at"] and d["earlier_paise"] > d["later_paise"]),
                blockers=_I17),),
    ("I17", "refund_snapshot_mismatch", "pending_refunds"): (
        _snapshot_totals(("4", lambda d: d["processed_paise"] < d["snapshot_paise"]
                          <= d["processed_paise"] + d["pending_paise"])),),
    ("I17", "refund_snapshot_mismatch", "missing_refund_evidence"): (
        _snapshot_totals(("5", lambda d: d["snapshot_paise"] > d["processed_paise"] + d["pending_paise"])),),
    ("I17", "refund_snapshot_mismatch", "snapshot_behind"): (
        _snapshot_totals(("6", lambda d: d["snapshot_paise"] < d["processed_paise"])),),
    ("I17", "refund_snapshot_mismatch", "amount_unknown"): (
        Variant("V-R1", _R, {"conditional_match": _BOOL}, blockers=_I17),),
    ("I17", "refund_snapshot_mismatch", "currency_unknown"): (
        Variant("V-R2", _R, {"conditional_match": _BOOL}, blockers=_I17),),
    ("I17", "refund_snapshot_mismatch", "currency_mismatch"): (
        Variant("V-R3", {**_R, "refund_currency": _in(*PRODUCER_CURRENCIES),
                         "donation_currency": _in(*PRODUCER_CURRENCIES)}, {"conditional_match": _BOOL},
                cond=lambda d: d["refund_currency"] != d["donation_currency"], blockers=_I17),),
    ("I17", "refund_snapshot_mismatch", "unsupported_currency"): (
        Variant("V-R4", {**_R, "refund_currency": lambda v: isinstance(v, str) and v not in PRODUCER_CURRENCIES},
                {"conditional_match": _BOOL}, blockers=_I17),
        Variant("V-D1", {"subject": _eq("donation"),
                         "donation_currency": lambda v: v is None or (isinstance(v, str)
                                                                    and v not in PRODUCER_CURRENCIES)},
                blockers=_I17)),
}


def _apply(fn, value, each):
    return fn(value, each) if getattr(fn, "uses_each", False) else fn(value)


def _matches(v: Variant, payload: dict, each=iter) -> bool:
    """The key-set rules run over the finding's field names (a fixed, emitter-defined set: constant size); every
    list-valued domain and cross-field rule scans through `each`."""
    keys = set(payload)
    if not (keys & RESERVED) <= (set(v.required) | set(v.optional)):  # an unlisted reserved field: not this variant
        return False
    if not set(v.required) <= keys:
        return False
    if not all(_apply(v.required[k], payload[k], each) for k in v.required):
        return False
    if not all(_apply(v.optional[k], payload[k], each) for k in v.optional if k in keys):
        return False
    return v.cond is None or bool(_apply(v.cond, payload, each))


def write_blockers(f, findings, replicas=None, each=iter) -> frozenset:
    """§4.2: the write blockers one finding carries. A finding of a variant class must match exactly one closed
    variant (§3.2), with `reason` validated as the discriminator outside the payload (revision 7); anything else
    refuses the whole report."""
    if f.cls not in SEVERITY:
        raise Refused(f"unknown class {f.cls!r}")
    if f.cls not in VARIANT_CLASSES:
        return frozenset()
    reason = f.detail.get("reason")
    if not isinstance(reason, str):
        raise Refused(f"missing or invalid reason on {f.invariant} {f.cls}")
    payload = {k: x for k, x in f.detail.items() if k != "reason"}
    for k in payload:
        if k not in RESERVED and k not in DIAGNOSTIC and not k.startswith("diag_"):
            raise Refused(f"unknown field {k!r} on {f.invariant} {f.cls}")
    cands = [v for v in VARIANTS.get((f.invariant, f.cls, reason), ()) if _matches(v, payload, each)]
    if len(cands) != 1:
        raise Refused(f"no single variant for {f.invariant} {f.cls} {reason!r} ({len(cands)} match)")
    v = cands[0]
    if v.cross_check is not None and not v.cross_check(f, findings, replicas):
        raise Refused(f"cross-check failed for {v.name}")
    return frozenset(v.blockers(reason, payload)) if v.blockers else frozenset()


def status_of(classes) -> str:
    """Status = the maximum severity over the emitted classes (C-IR6). An unknown class refuses the report."""
    worst = 0
    for cls in classes:
        if cls not in SEVERITY:
            raise Refused(f"unknown class {cls!r}")
        worst = max(worst, RANK[SEVERITY[cls]])
    return STATUS_OF[worst]


def gates(status: str, complete: bool, state: str, counts: dict, blockers=frozenset()) -> dict:
    """The §4.3 gates. activation_complete also needs the 6a-3 second report-only reconcile to plan zero changes,
    which verify never attests (§4.3, §9.1): it is therefore ALWAYS false in a verify report (CR-1). The part verify
    can establish (full scope, active, status clean) is reported separately as activation_verification_ready: clean
    is necessary, never sufficient. Nothing in a report activates or authorizes activation. `complete` is SCOPE
    completeness only; `blockers` (revision 7 §4.3) closes both write-capable preconditions."""
    full_active = complete and state == "active"
    violations = {c: n for c, n in counts.items() if SEVERITY[c] == "violation" and n}
    recovery_ok = full_active and not (set(violations) - {"overdue_reconciliation"}) and not blockers
    g = {"reconcile_precondition": full_active and not violations and not blockers,
         "recovery_precondition": recovery_ok,
         "activation_verification_ready": full_active and status == "clean",
         "activation_complete": False}  # needs the unattested 6a-3 condition (NOT_ATTESTED)
    if set(g) != set(GATE_KEYS) or g["activation_complete"] or (
            g["activation_verification_ready"] and (status != "clean" or not complete)) or (  # the §9 invariant
            blockers and (g["reconcile_precondition"] or g["recovery_precondition"] or status == "clean")):
        raise Refused("gate invariant violated")
    return g


# ── I10 (revision 7 §5): migration-derived expectations, classified over captured catalog rows ───────────────────
OWNER, MIGRATOR = "hyperchat_owner", "hyperchat_migrator"
APP_ROLES = (OWNER, MIGRATOR, *RUNTIME_ROLES)  # deploy/postgres/roles.sql
DONATION_WRITERS = ("hyperchat_app", "hyperchat_worker")  # 0007 RUNTIME table DML
ROLE_ATTRS = {"super": "rolsuper", "createrole": "rolcreaterole", "createdb": "rolcreatedb",
              "replication": "rolreplication", "bypassrls": "rolbypassrls"}
PROTECTED_TABLES = NO_RUNTIME_WRITES
RIGHTS_RELS = (*PROTECTED_TABLES, *APPEND_ONLY_EVIDENCE, "donations")
READ_RELATIONS = ("alembic_version", "donations", "streamers", "streamer_donator_totals", "donation_credit_events",
                  "donation_reversals", "donation_accounting_evaluations", "payment_integrity_events",
                  "payment_integrity_current", "payment_accounting_state", "payment_accounting_events",
                  "payment_accounting_runs", "payment_webhook_events")
OWNED_RELATIONS = tuple(r for r in READ_RELATIONS if r != "alembic_version")  # alembic_version: unverified
# 6a-2.12 (run-7): the pg_class.relkind a watched relation must have; every other one is a plain table ("r"). A
# same-named view (or matview, partitioned or foreign table) owned by the owner passes ownership and the rules check
# (a view's own "_RETURN" is allowed). 0029 creates payment_integrity_current as a view.
RELATION_KINDS = {"payment_evidence_rows": "v",  # 0157's view
                  "payment_integrity_current": "v", "payment_payout_blocks": "v",  # 0029's and 0084's views
                  "payment_provider_current": "v", "payment_case_current": "v", "provider_case_proofs": "v",  # 9159's
                  "payment_refund_queue": "v"}  # 0076's view, watched from 0089
SCHEMA_OWNER_CANDIDATES = frozenset({"pg_database_owner", OWNER})  # the exact one is derived in Phase 2B
TRIGGER_RELS = (*PROTECTED_TABLES, *APPEND_ONLY_EVIDENCE, "donations")
# (relation, trigger) -> (function, timing, level, events), from the 0004-0034 DDL; no WHEN, no args, no UPDATE OF
TRIGGER_PINS = {
    ("donations", "donations_set_updated_at"): ("set_updated_at", "BEFORE", "ROW", frozenset({"UPDATE"})),
    ("donations", "donations_require_eligible_creator"):
        ("donations_require_eligible_creator", "BEFORE", "ROW", frozenset({"INSERT"})),
    ("donations", "donations_protect_history_columns"):
        ("donations_protect_history_columns", "BEFORE", "ROW", frozenset({"INSERT", "UPDATE"})),
    ("donations", "donations_credit_writer"):
        ("donations_credit_writer", "BEFORE", "ROW", frozenset({"INSERT", "UPDATE"})),
    ("donations", "donations_credit_delete_guard"):
        ("donations_credit_delete_guard", "BEFORE", "ROW", frozenset({"DELETE"})),
    ("donations", "donations_credit_delete_guard_truncate"):
        ("donations_credit_delete_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
    ("donation_credit_events", "donation_credit_events_guard"):
        ("donation_credit_events_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
    ("donation_credit_events", "donation_credit_events_guard_truncate"):
        ("donation_credit_events_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
    **{(t, f"{t}_guard"): ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))
       for t in APPEND_ONLY_EVIDENCE},
    **{(t, f"{t}_guard_truncate"): ("payment_evidence_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))
       for t in APPEND_ONLY_EVIDENCE},
    ("payment_accounting_state", "payment_accounting_state_guard"):
        ("payment_accounting_state_guard", "BEFORE", "ROW", frozenset({"INSERT", "UPDATE", "DELETE"})),
    **{(t, f"{t}_guard"): ("payment_accounting_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))
       for t in ("payment_accounting_events", "payment_accounting_runs")},
    **{(t, f"{t}_guard_truncate"): ("payment_accounting_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))
       for t in ("payment_accounting_state", "payment_accounting_events", "payment_accounting_runs")},
}


class _Unverified:
    """A baseline value that only the pristine PG15 / PG17 derivation (Phase 2B) can pin: never compared, and its
    presence keeps I10 failed closed (baseline_unverified)."""

    def __repr__(self):
        return "UNVERIFIED"


UNVERIFIED = _Unverified()
_SP, _SPC = ("search_path=pg_catalog, public",), ("search_path=pg_catalog",)
_SPT = ("search_path=pg_catalog, public, pg_temp",)  # 0043: pg_temp last in every SECURITY DEFINER search path
_SPT_ONLY = ("search_path=pg_catalog, pg_temp",)  # 0052 (design rev2 §5.5): no public, every object qualified
_ARGS_APPLY = "p_donation uuid, p_reversed bigint, p_hold text, p_flags text[], p_refs text[]"


def _fn(args, returns, lanname, config, volatile="v", strict=False):
    """A CREATE FUNCTION header. `strict` (P1, N5): proisstrict; the key exists only when True (default False)."""
    out = {"args": args, "returns": returns, "lanname": lanname, "proconfig": config, "provolatile": volatile}
    return {**out, "strict": True} if strict else out


# CREATE FUNCTION headers of the head migrations (0001, 0020, 0029-0034); identity-argument text is unverified
FN_EXPECT = {
    "set_updated_at": _fn("", "trigger", "plpgsql", ("search_path=public",)),
    "donations_require_eligible_creator": _fn("", "trigger", "plpgsql", None),
    "payment_evidence_guard": _fn("", "trigger", "plpgsql", _SPC),
    "donations_protect_history_columns": _fn("", "trigger", "plpgsql", _SP),
    "donation_credit_events_guard": _fn("", "trigger", "plpgsql", _SPC),
    "donations_credit_writer": _fn("", "trigger", "plpgsql", _SP),
    "donations_credit_delete_guard": _fn("", "trigger", "plpgsql", _SPC),
    "payment_accounting_state_guard": _fn("", "trigger", "plpgsql", _SP),
    "payment_accounting_append_only": _fn("", "trigger", "plpgsql", _SP),
    # U-3 (A5b; A5a-R2 reconciled A = B = C on PG15 / PG17): the identity text of the two OUT arguments, no IN ones
    "payment_accounting_lock_state": _fn("OUT state text, OUT dispute_mode text", "record", "sql", _SP),
    "payment_evidence_fp": _fn("p_donation uuid", "text", "sql", _SP, volatile="s"),
    "donation_accounting_core": _fn(_ARGS_APPLY + ", p_cause text, p_run bigint", "text", "plpgsql", _SP),
    "donation_accounting_apply": _fn(_ARGS_APPLY, "text", "plpgsql", _SP),
    "payment_accounting_set_state": _fn("p_state text, p_mode text, p_operator text, p_reason text, p_ref text",
                                        "text", "plpgsql", (*_SP, "lock_timeout=5s")),
    "payment_accounting_open_run": _fn("p_command text, p_operator text, p_reason text, p_ref text, p_scope jsonb",
                                       "bigint", "sql", _SP),
    "payment_accounting_reconcile": _fn(_ARGS_APPLY + ", p_run bigint", "text", "plpgsql", _SP),
    "payment_accounting_keep": _fn("p_donation uuid, p_run bigint", "text", "plpgsql", _SP),
    "payment_accounting_apply_evaluation": _fn("p_donation uuid, p_reversed bigint, p_flags text[], p_refs text[], "
                                               "p_run bigint", "text", "plpgsql", _SP),
    "payment_accounting_revert": _fn("p_donation uuid, p_run bigint", "text", "plpgsql", _SP),
}
assert set(FUNCTION_PINS) <= set(FN_EXPECT) and {p[0] for p in TRIGGER_PINS.values()} <= set(FN_EXPECT)
FN_NAMES = tuple(sorted(FN_EXPECT))
# §5.4 function ACL baseline beyond the owner: (grantee, EXECUTE, is_grantable false); migration-derived
FN_ACL_BASELINE = {
    "donation_accounting_apply": frozenset({"hyperchat_app"}),        # 0034 APP_EXECUTE
    "payment_accounting_lock_state": frozenset({"hyperchat_app"}),    # 0034
    "set_updated_at": frozenset(DONATION_WRITERS),                    # 0007 GRANT ... TO RUNTIME
    "donations_require_eligible_creator": frozenset({"PUBLIC"}),      # 0020: the global default PUBLIC EXECUTE
}
# The head registry: every migration from 0034 on, in revision order, with the I10 objects it adds or replaces
# (OD-35-V for 0035: derived from its text, md5 of the rendered prosrc, as the 0034 pins above). A head's
# expectations are 0034's plus EVERY delta up to and including it (head_expectations).
# Scope (what I10 sees): functions by the pinned names only (FN_EXPECT and the deltas' "functions"), and triggers on
# TRIGGER_RELS only (the accounting tables, the evidence tables and donations). Triggers and functions on any other
# relation (streamers, streamer_voice_tiers, user_invites, jobs, kyc_*, stepup_*, the onboarding tables) are neither
# verified nor flagged. A migration that leaves that scope alone registers no_payment_delta(why); one that creates or
# replaces a pinned function, or creates a trigger on a TRIGGER_RELS table, must register it here, or I10 reports
# missing / body_drift / unexpected_trigger (fail closed). test_verify_rev7_units checks every migration file
# against this registry from its text, so a no_payment_delta marker cannot hide such a change.
#
# P1 (6a-2.10): the per-head keys, each folded in revision order from its head on (head_expectations):
#   functions / pins / triggers / configs  as before (configs: proconfig of an FN_EXPECT function)
#   definers        frozenset: functions that are SECURITY DEFINER from this head on (added to DEFINER_FUNCTIONS)
#   fn_acls         {name: frozenset(grantee)}: the exact non-owner EXECUTE holders; replaces that name's entry
#   relations       {rel: {"data": bool}}: added to every catalog scope (ownership, row-security refusal, rights,
#                   ACL, triggers); data False = no data query may name it (asserted over _APPROVED_SQL below)
#   adopted         {name: {"expect": _fn(...), "pin": md5, "acl": frozenset}}: an EXISTING function pinned from
#                   this head on without being created in that migration's text
#   table_acls      {rel: {grantee: (privs...)} | OWNER_ONLY}: replaces that relation's _TABLE_GRANTS entry
#   runtime_rights  {rel: frozenset((grantee, priv))}: the effective runtime rights allowed on a scoped relation other
#                   than donations; replaces that relation's entry (0034: RUNTIME_RIGHTS)
#   schema_usage    frozenset: roles granted USAGE on schema public from this head on, added to the I2 baseline (0053:
#                   hyperchat_payrecovery calls public.payment_recover_captured); the migration text must grant exactly it
#   roles           {name: {"login": bool, "inherit": bool}}: an application role from this head on. roles.sql is
#                   cluster-wide, so it may exist earlier: then it is checked (attributes, edges, rights: it must hold
#                   nothing below its head), and only its absence from this head on is flagged.
#   column_acls     {rel: frozenset((column, grantee, privilege))}: the exact column-level ACL entries of a scoped
#                   relation (I6, N12); replaces that relation's entries (0034: none, COLUMN_ACL_BASELINE)
#   memberships     frozenset((member, role)): one more designed membership edge from this head on, required and only with
#                   INHERIT FALSE, SET TRUE, ADMIN FALSE. Only APPROVED_MEMBERSHIPS may be registered (Q-87); below its
#                   head, and on a server before 16 (no such options), the edge is refused like any other.
#   holdings        {role: frozenset((kind, object, column, privilege))}: exactly what the role owns and is granted in
#                   the whole database from this head on (below it: nothing)
#   owners          {function: role}: an expected function that does not belong to hyperchat_owner
# Catalog queries read the union over all heads (the newest head's expectations); rows of a relation or an adopted
# function not yet in the database head's scope are ignored, so a later head's object is "expected absent".
_SCOPE_ARGS = "p_scope jsonb, p_created timestamp with time zone, p_command text, p_donation uuid"
COLUMN_ACL_BASELINE = frozenset()  # I6: no column-level grant targets the scoped tables at 0034 (N12: column_acls)
OWNER_ONLY = "owner-only"  # table_acls: no non-owner entry; a bare {} is refused (never read as "no entry")
RUNTIME_RIGHTS = {t: frozenset({("hyperchat_app", "INSERT")}) for t in APPEND_ONLY_EVIDENCE}  # 0034: app INSERT only
# login as roles.sql creates it; inherit None = not compared (roles.sql makes only the migrator NOINHERIT)
ROLE_EXPECT = {n: {"login": n != OWNER, "inherit": False if n == MIGRATOR else None} for n in APP_ROLES}
DELTA_KEYS = ("functions", "pins", "triggers", "configs", "definers", "fn_acls", "relations", "adopted", "table_acls",
              "runtime_rights", "roles", "schema_usage", "column_acls", "memberships", "holdings", "owners",
              "data_reads")  # 0088: an earlier catalog-only relation the verifier reads from this head on


def _delta(why: str, **keys) -> dict:
    """A head's registry entry: every key, empty unless given."""
    assert set(keys) <= set(DELTA_KEYS), keys
    return {**{k: frozenset() if k in ("definers", "schema_usage", "data_reads", "memberships") else {}
               for k in DELTA_KEYS},
            **keys, "why": why}


def no_payment_delta(why: str) -> dict:
    """A registered head that adds or replaces nothing I10 verifies (why: the migration and why it is out of scope)."""
    return _delta("no payment-object delta: " + why)


# Owner decision Q-87 (2026-12-15): the one membership besides owner -> migrator; another needs its own decision
APPROVED_MEMBERSHIPS = frozenset({(OWNER, "hyperchat_history")})
# 0114: the columns hyperchat_history may read (never an amount, a currency or a reference), by relation
_HISTORY_PAYMENT = {
    "payment_refund_confirmations": ("actor_user_id", "created_at"),
    "ledger_settlement_batches": ("imported_at", "imported_by"),
    "ledger_settlement_receipts": ("entered_at",),
    "ledger_settlement_sync_requests": ("requested_at", "requested_by"),
    "ledger_payout_rules": ("recorded_at",),
    "ledger_creator_rates": ("actor_user_id", "recorded_at", "streamer_id"),
    "payment_recovery_events": ("created_at",),
    "payment_security_events": ("created_at",),
    "payment_evidence_mismatch_resolutions": ("resolved_at",),
    "stripe_reconciler_resolutions": ("resolved_at",),
}
HISTORY_COLUMNS = {**_HISTORY_PAYMENT, "kyc_identity_match_resolutions": ("created_at", "reviewer_user_id"),
                   "onboarding_settings_events": ("auto_activation", "created_at"), "stepup_events": ("at", "event")}
# 0150: read by the same function; each of its rows names an administrator
_HISTORY_OWNER_RECORDS = {
    "ledger_creator_reserve_events": ("actor_user_id", "recorded_at", "streamer_id"),
    "ledger_adjustments": ("actor_user_id", "recorded_at", "streamer_id"),
    "ledger_payout_restore_confirmations": ("actor_user_id", "confirmed_at"),
}
_HISTORY_ARGS = "p_since timestamp with time zone, p_until timestamp with time zone"
# 0156: the settlement sync switch in the same history; never its reason, grant or id
_HISTORY_SWITCH = {"ledger_settlement_sync_switches": ("changed_at", "changed_by", "enabled", "provider")}
HISTORY_COLUMNS_0156 = {**HISTORY_COLUMNS, **_HISTORY_OWNER_RECORDS, **_HISTORY_SWITCH}


def _history_holdings(columns: dict) -> dict:
    """Everything hyperchat_history owns and is granted when it may read `columns`."""
    return {"hyperchat_history": frozenset({
        ("function", f"public.admin_closed_history({_HISTORY_ARGS})", "", "OWNER"), ("schema", "public", "", "USAGE"),
        *(("column", f"public.{rel}", c, "SELECT") for rel, cols in columns.items() for c in cols)})}


# 0054 (P5): the state columns the runtime roles may UPDATE, the monitor's donations columns, the new definers
_P5_RUNTIME = ("hyperchat_app", "hyperchat_worker")
_P5_OUTBOX_STATE = ("status", "attempts", "available_at", "locked_by", "locked_until", "published_at", "last_error")
_P5_JOB_STATE = ("status", "attempts", "available_at", "locked_by", "locked_until", "started_at", "completed_at",
                 "last_error", "result")
_P5_MONITOR_COLUMNS = ("id", "provider_order_id", "provider_payment_id", "payment_status", "payment_account",
                       "legacy_source_table", "created_at")
_P5_DEFINERS = ("realtime_emit", "job_enqueue", "system_alert_record", "system_alert_claim", "system_alert_delivered",
                "realtime_outbox_purge", "jobs_purge", "donation_audio_replay", "payment_monitor_alert",
                "payment_monitor_heartbeat", "payment_launch_readiness")


def _with_pg_temp(name: str) -> tuple:
    """0043: the function's proconfig with search_path = pg_catalog, public, pg_temp; every other setting kept."""
    config = FN_EXPECT[name]["proconfig"]
    assert config[0] == _SP[0], name
    return (*_SPT, *config[1:])

_W5_TABLES = ("ledger_payout_rules", "ledger_review_thresholds", "ledger_adjustments", "ledger_payout_instructions",
              "ledger_payout_instruction_voids")  # 0075
_BATCH_TABLES = ("ledger_payout_approval_policy", "ledger_payout_batches", "ledger_payout_batch_lines",
                 "ledger_payout_batch_events", "ledger_payout_manifests")  # 0090
_EXPORT_TABLES = ("ledger_payout_exports", "ledger_payout_export_deliveries")  # 0097
_SYNC_CONTROL_TABLES = ("ledger_settlement_sync_switches", "ledger_settlement_sync_config_reports")  # 0156
_RESERVE_TABLES = ("ledger_platform_reserve_limits", "ledger_platform_reserve_movements")  # 0101
_OWNER_RECORD_TABLES = ("ledger_settlement_transfers", "ledger_settlement_transfer_payouts",  # 0124
                        "ledger_settlement_transfer_retentions", "ledger_settlement_retention_classes",
                        "ledger_settlement_documents", "ledger_settlement_transfer_deductions")
_DEBT_RECORD_TABLES = ("ledger_payout_instruction_shares", "ledger_reinstatement_marks", "ledger_reinstatement_notes")
_RESERVE_STEP_TABLES = ("ledger_creator_reserve_events", "ledger_payout_restore_confirmations")  # 0150
_PAYOUT_EXPORT_PINS = {  # md5(prosrc), read on PG17 (CI is PG17 only); the replaced 0090 functions (every payout action
    # now takes the payout lock through ledger_payout_lock; the close applies 0084's blocks, LB-0090), the W4 check, the
    # export, and the L2 fence's lock helper and trigger function; reject is owner-only (owner decision 12-13)
    "ledger_payout_batch_problem": "0b2e6cc8f1fdb01f2640306c2edcd3ae",
    "ledger_payout_batch_approve": "c6295e9d28597aec472531df94cee1ac",
    "ledger_payout_manifest_build": "ca9131bfb76983790105b40f447054e3",
    "ledger_payout_batch_reject": "8559319fb8fe27abf88ce8b61c9ae365",
    "ledger_payout_walk_prepare": "4a4ffe9282e8faf7ec9d1936969ad14a",
    "ledger_payout_batch_close": "9f74bd62255021c4088e12ccea8307aa",
    "ledger_payout_batch_payment_block": "4b6d7010ad95cfd11adf7b63d2218319",
    "ledger_payout_export_batch": "e099df8d663badb046ea8ddeea61ae2b",
    "ledger_payout_lock": "fe80fc79d14d4870ad78b721c542ff18",
    "payout_source_fence": "911b4f82a13a5ed0b3b0fe1e614d8e38"}
# L2 (owner 12-13): every base table the 0084 block / gate predicates and 0075's figures read (0097's FENCED)
_PAYOUT_FENCED = ("donation_accounting_evaluations", "donation_reversals", "donations", "ledger_adjustments",
                  "ledger_entries", "ledger_payout_instruction_voids", "ledger_payout_instructions",
                  "ledger_payout_rules", "payment_accounting_state", "payment_evidence_mismatch_resolutions",
                  "payment_integrity_events", "payment_monitor_runs", "payment_reversal_monitor_runs",
                  "payment_webhook_events", "stripe_charge_snapshots", "stripe_reconciler_findings",
                  "stripe_reconciler_resolutions")
_PAYOUT_BATCH_PINS = {  # md5(prosrc), read on PG17 and PG15 (identical)
    "ledger_payout_config_guard": "88b99029f5247314660830730c2ec317",
    "ledger_payout_account_fingerprint": "852476f13dbcbc611656f98d1b0a6dae",
    "ledger_payout_walk_prepare": "afa1d3b6e0f047ae1738ed92a64782a0",
    "ledger_payout_walk_candidates": "8ddefa171000df48d60a4a8a2cc415f5",
    "ledger_payout_batch_close": "48b9528209aa397949d3800bd7087721",
    "ledger_payout_batch_problem": "d7fcf776b42ecd412ce077018a9aefd3",
    "ledger_payout_batch_approve": "1913b057e1f0a1cb466158aba7bb5dd8",
    "ledger_payout_batch_reject": "8d193c7b574c65005ad5bfe568c4f847",
    "ledger_payout_manifest_build": "ddf83d03a5a8d190c031e164d5fe0c3d"}

_W8_FNS = ("payment_monitor_alert", "payment_monitor_heartbeat", "payment_stripe_coverage", "payment_reconciler_record",
           "payment_monitor_expiry_alerts", "payment_recover_captured_stripe", "payment_launch_readiness",
           "payment_payout_gate", "payment_payout_block_rows")  # 0088

_W4B_FNS = ("payment_payout_block_rows", "payment_payout_gate", "payment_payout_clearance_issue",
            "payment_payout_clearance_check", "payment_accounting_settle_failed", "payment_reversal_monitor",
            "payment_reversal_monitor_failed", "payout_blocks_in_force")  # 0084


# 9159: the tables whose rows a guard trigger checks, those behind the payout fence, and who reads which column
_CASE_RECORDED = ("administrator_persons", "provider_case_reports", "provider_case_answers")
_CASE_FENCED = ("provider_case_reports", "provider_case_answers", "provider_case_ends")
_CASE_COLUMNS = {
    "provider_case_reports": {
        "hyperchat_app": ("id", "donation_id", "dispute_ref", "statement", "actor_user_id", "recorded_at"),
        "hyperchat_readonly": ("id", "donation_id", "dispute_ref", "payment_id", "phase", "statement", "amount_paise",
                               "currency", "deducted_paise", "provider_at", "recorded_at")},
    "provider_case_answers": {"hyperchat_app": ("id", "report_id", "answer", "actor_user_id", "recorded_at"),
                              "hyperchat_readonly": ("id", "report_id", "answer", "recorded_at")},
    "provider_case_ends": {"hyperchat_readonly": ("answer_id", "ended_at")}}
HEAD_DELTAS = {
    "0034": _delta("the base: every value above"),
    "0035": _delta(
        "OD-35-V: the F-7 ack guard and the F-11 scope check, and the four run-bound owner functions",
        functions= {"payment_accounting_ack_guard": _fn("", "trigger", "plpgsql", _SP),
                      "payment_accounting_scope_covers": _fn(_SCOPE_ARGS, "boolean", "plpgsql", _SP, volatile="s")},
        pins={"payment_accounting_ack_guard": "68d17111c7148d8235b990dc8cfad4fc",
                 "payment_accounting_scope_covers": "5a76bcd9e3fa99a913a78e5c0c3683eb",
                 "payment_accounting_reconcile": "e4bb1de5c6e0e4a85c81e7ac68cc81b4",
                 "payment_accounting_keep": "5a046a34f622f154a382a7a2506fc9fc",
                 "payment_accounting_apply_evaluation": "dcd997d14f6e302be6c4255335141e36",
                 "payment_accounting_revert": "0b16c1eff5dda4450c1b979277241833"},
        triggers={("donation_accounting_evaluations", "donation_accounting_evaluations_ack_guard"):
                  ("payment_accounting_ack_guard", "BEFORE", "ROW", frozenset({"INSERT", "UPDATE"}))},
        # P1: 0035 revokes both new functions from every role and PUBLIC (owner only, as the default expected)
        fn_acls={"payment_accounting_ack_guard": frozenset(), "payment_accounting_scope_covers": frozenset()},
    ),
    "0036": no_payment_delta("PAY-14 creator pricing limits: runtime-role triggers on streamers and "
                             "streamer_voice_tiers (not TRIGGER_RELS), no pinned function"),
    "0037": no_payment_delta("SEC-A soundboard / reopen step-up anchors and NV-3 (the applicant's address in "
                             "application.approve): step-up guards only, no payment object"),
    "0038": no_payment_delta("onboarding invite guard exception: onboarding_issue_invite (lifecycle-only definer) "
                             "and the user_invites step-up guard (not TRIGGER_RELS), no pinned function"),
    "0039": no_payment_delta("creator image records: the creator_image_uploads table and its guard trigger (not "
                             "TRIGGER_RELS), no pinned function"),
    "0040": no_payment_delta("several Didit accounts: kyc_* tables, triggers and functions (not TRIGGER_RELS); "
                             "creator_donation_block and the donations trigger unchanged, no pinned function"),
    "0041": no_payment_delta("PAN evidence: kyc_* tables, triggers and functions (not TRIGGER_RELS); the donation "
                             "rule unchanged, no pinned function"),
    "0042": no_payment_delta("automatic activation: onboarding_* tables and functions, the streamers step-up guard "
                             "(not TRIGGER_RELS); kyc_change_creator_status and the donation rule unchanged, no "
                             "pinned function"),
    "0043": _delta(
        "security audit 2026-11-26: pg_temp last in the search_path of the 11 SECURITY DEFINER payment "
        "functions (ALTER FUNCTION: proconfig only, bodies and pins unchanged)",
        configs={name: _with_pg_temp(name) for name in DEFINER_FUNCTIONS},
    ),
    "0044": no_payment_delta("security audit run-4: a BEFORE INSERT guard on streamers refuses a claimed or "
                             "soundboard-enabled new creator from the API roles (not TRIGGER_RELS), no pinned function"),
    "0045": no_payment_delta("security audit run-4: kyc_change_creator_status, kyc_account_revoke and "
                             "kyc_receive_webhook re-created (KYC witness events; revoked accounts' webhooks "
                             "ignored); creator_donation_block and the donations trigger unchanged, no pinned function"),
    "0046": no_payment_delta("per-mode moderation: streamers columns, and a CHECK constraint (no trigger) on donations "
                             "that refuses a message with an attachment; TRIGGER_PINS, ACLs and pinned functions "
                             "unchanged"),
    "0047": no_payment_delta("AI sound effects and music in the HyperSound option: streamers and donations columns, a "
                             "CHECK constraint (no trigger) on donations, an index on tts_moderation_audit; TRIGGER_PINS, "
                             "ACLs and pinned functions unchanged"),
    "0048": no_payment_delta("security audit run-5: kyc_receive_webhook re-created (a revoked Didit account's "
                             "declines and expiries are recorded, never an approval); no pinned function"),
    "0049": no_payment_delta("order prefixes: a streamers trigger (not TRIGGER_RELS) assigns, keeps unique and prefix-free "
                             "and freezes them; an index and owner-only functions; no pinned function"),
    "0050": no_payment_delta("live exchange rates: an exchange_rates table and its record function, two donations "
                             "columns (the rate checkout used) and two CHECK constraints (no trigger) on donations; "
                             "TRIGGER_PINS, ACLs of the pinned tables and pinned functions unchanged"),
    "0051": no_payment_delta("email verification: users and user_signups columns and CHECKs, two token tables, an auth "
                             "guard trigger on one of them and an insert trigger on user_signups (neither TRIGGER_RELS); "
                             "no pinned function"),
    "0052": _delta(
        "payment authenticity P2 (inert, design P0 §4.1): the owner-only webhook secrets and their audit, the "
        "database signer and integrity parser (EXECUTE app, called by nothing until the shadow comparison is on), "
        "kyc_hmac_sha256 adopted; two SEC-07 and two SEC-08 amount CHECKs and two NULL evidence columns (no trigger, "
        "no grant change on donations or the evidence tables); SEC-08 revokes payout_accounts (not a scoped "
        "relation) from app and worker",
        functions={"razorpay_webhook_signer": _fn("p_raw bytea, p_signature text", "text[]", "plpgsql", _SPT_ONLY,
                                                  volatile="s"),
                   "razorpay_integrity_parse": _fn("p_raw bytea", "jsonb", "plpgsql", _SPT_ONLY, volatile="i"),
                   "payment_webhook_secrets_audit": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        pins={"razorpay_webhook_signer": "5764843aa63599b8ec87400ffbd812a7",
              "razorpay_integrity_parse": "ed630ac38aaec84517bb2abc05379a47",
              "payment_webhook_secrets_audit": "7fc398d569f81166a1ac4a5cf3152b63"},
        triggers={("payment_security_events", "payment_security_events_guard"):
                  ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("payment_security_events", "payment_security_events_guard_truncate"):
                  ("payment_evidence_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("payment_webhook_secrets", "payment_webhook_secrets_audit"):
                  ("payment_webhook_secrets_audit", "AFTER", "ROW", frozenset({"INSERT", "UPDATE", "DELETE"})),
                  ("payment_webhook_secrets", "payment_webhook_secrets_audit_truncate"):
                  ("payment_webhook_secrets_audit", "AFTER", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"razorpay_webhook_signer"}),
        fn_acls={"razorpay_webhook_signer": frozenset({"hyperchat_app"}),
                 "razorpay_integrity_parse": frozenset({"hyperchat_app"}),
                 "payment_webhook_secrets_audit": frozenset()},
        # payment_webhook_secrets: catalog only (the verifier runs as readonly, which may never read a secret)
        relations={"payment_webhook_secrets": {"data": False}, "payment_security_events": {"data": True}},
        adopted={"kyc_hmac_sha256": {  # 0022's body, unchanged since; payment-critical from this head on
            "expect": _fn("p_key bytea, p_message bytea", "bytea", "plpgsql", _SPC, volatile="i", strict=True),
            "pin": "be6c39a3c9dd01b6c8f9102b080820e5", "acl": frozenset()}},
        table_acls={"payment_webhook_secrets": OWNER_ONLY,
                    "payment_security_events": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"payment_webhook_secrets": frozenset(), "payment_security_events": frozenset()},
    ),
    "0053": _delta(
        "payment authenticity P4 (enforcement, design P0 §4.2): the receive definer (the only completion path for the "
        "API) and the single-operator recovery definer, the donations authenticity guard (BEFORE INSERT / UPDATE / "
        "DELETE: no runtime success, payment id or status-token change, no runtime DELETE of a paid donation), the "
        "evidence INSERT revoked from app, the append-only recovery audit, the recovery role (no edges) with schema "
        "USAGE",
        functions={"razorpay_webhook_receive": _fn("p_raw bytea, p_signature text, p_header_event_id text, "
                                                   "p_received_at timestamp with time zone, p_moderation jsonb",
                                                   "jsonb", "plpgsql", _SPT_ONLY),
                   "payment_recover_captured": _fn("p_order_id text, p_evidence jsonb, p_operator text, p_reason "
                                                   "text, p_amount_ack text", "jsonb", "plpgsql", _SPT_ONLY),
                   "donations_authenticity_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        pins={"razorpay_webhook_receive": "bfc67a10738b1795b6084b798d06c15a",
              "payment_recover_captured": "21843971b091d74b2c8ed0d79f8b3da7",
              "donations_authenticity_guard": "d713fab985ea20bb7f15050082d44779"},
        triggers={("donations", "donations_authenticity_guard"):
                  ("donations_authenticity_guard", "BEFORE", "ROW", frozenset({"INSERT", "UPDATE", "DELETE"})),
                  ("payment_recovery_events", "payment_recovery_events_guard"):
                  ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("payment_recovery_events", "payment_recovery_events_guard_truncate"):
                  ("payment_evidence_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"razorpay_webhook_receive", "payment_recover_captured"}),
        fn_acls={"razorpay_webhook_receive": frozenset({"hyperchat_app"}),
                 "payment_recover_captured": frozenset({"hyperchat_payrecovery"}),
                 "donations_authenticity_guard": frozenset()},
        relations={"payment_recovery_events": {"data": True}},
        table_acls={"payment_webhook_events": {"hyperchat_app": ("SELECT",), "hyperchat_readonly": ("SELECT",)},
                    "payment_integrity_events": {"hyperchat_app": ("SELECT",), "hyperchat_readonly": ("SELECT",)},
                    "payment_recovery_events": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"payment_webhook_events": frozenset(), "payment_integrity_events": frozenset(),
                        "payment_recovery_events": frozenset()},
        roles={"hyperchat_payrecovery": {"login": True, "inherit": False}},
        schema_usage=frozenset({"hyperchat_payrecovery"}),
    ),
    "0054": _delta(
        "payment authenticity P5 (SEC-03 launch gate, SEC-06 monitor; design P0 §4.3): realtime_outbox, jobs and "
        "system_alerts become scoped (catalog only): no runtime INSERT or DELETE, the state columns by column grant, "
        "the state guards; their SECURITY DEFINER writers, the alert delivery and monitor definers and the readiness "
        "check; donations_audio_guard on donations; the monitor's column SELECT on donations",
        functions={
            "realtime_outbox_state_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
            "jobs_state_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
            "donations_audio_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
            "realtime_emit": _fn("p_streamer uuid, p_event text, p_subject uuid, p_facts jsonb", "boolean", "plpgsql",
                                 _SPT_ONLY),
            "job_enqueue": _fn("p_kind text, p_dedupe_key text, p_payload jsonb, p_delay_seconds double precision",
                               "uuid", "plpgsql", _SPT_ONLY),
            "system_alert_record": _fn("p_kind text, p_source text, p_code text, p_context jsonb", "uuid", "plpgsql",
                                       _SPT_ONLY),
            "system_alert_claim": _fn("p_max integer, p_base_seconds double precision", "jsonb", "sql",
                                      _SPT_ONLY),
            "system_alert_delivered": _fn("p_id uuid, p_outcome text, p_reason text", "text", "plpgsql", _SPT_ONLY),
            "realtime_outbox_purge": _fn("p_dry_run boolean", "bigint", "plpgsql", _SPT_ONLY),
            "jobs_purge": _fn("p_dry_run boolean", "bigint", "plpgsql", _SPT_ONLY),
            "donation_audio_replay": _fn("p_streamer uuid, p_donation uuid, p_actor_user uuid, p_actor_label text",
                                         "text", "plpgsql", _SPT_ONLY),
            "payment_monitor_alert": _fn("p_order_id text, p_payment_id text, p_account text", "uuid", "plpgsql",
                                         _SPT_ONLY),
            "payment_monitor_heartbeat": _fn("p_ok boolean, p_checked integer, p_alerted integer, p_error text",
                                             "bigint", "plpgsql", _SPT_ONLY),
            "payment_launch_readiness": _fn("", "jsonb", "plpgsql", _SPT_ONLY),
            "system_alert_rearm": _fn("p_alert uuid, p_operator text, p_reason text", "uuid", "plpgsql", _SPT_ONLY)},
        pins={"realtime_outbox_state_guard": "f38605d7a38bcde8e7d52d12886a8813",
              "jobs_state_guard": "47aa96a979db69720d9f3041d500c0c2",
              "donations_audio_guard": "4c2ce484129530171b6021d430528cd3",
              "realtime_emit": "03e08368bf4b78672e5e6db8087640b7",
              "job_enqueue": "817344ea0f8a4195c34455cfaf8ced9f",
              "system_alert_record": "a4c636b45ea8d0808c8c5fd1b9ba4035",
              "system_alert_claim": "15acd646c27410ff8518f48c4c718de4",
              "system_alert_delivered": "a2ecef356cb454d07555d761bb4c0459",
              "realtime_outbox_purge": "e622a8adc91405976fad7b518ffc729d",
              "jobs_purge": "85abf547af619f5ba004d2ab58614b5b",
              "donation_audio_replay": "e81609626e8ff018d956da48b93bcd9c",
              "payment_monitor_alert": "de88116266e0b32279970f8a00118dfe",
              "payment_monitor_heartbeat": "dd70b2098ce65fce2adfd85ebbd22e78",
              "payment_launch_readiness": "635a411292d7a5cb68de8b4ddde4a99f",
              "system_alert_rearm": "2ae5cf22980b847609859d2b4261baba"},
        triggers={("realtime_outbox", "realtime_outbox_set_updated_at"):
                  ("set_updated_at", "BEFORE", "ROW", frozenset({"UPDATE"})),
                  ("realtime_outbox", "realtime_outbox_state_guard"):
                  ("realtime_outbox_state_guard", "BEFORE", "ROW", frozenset({"UPDATE"})),
                  ("jobs", "jobs_set_updated_at"): ("set_updated_at", "BEFORE", "ROW", frozenset({"UPDATE"})),
                  ("jobs", "jobs_state_guard"): ("jobs_state_guard", "BEFORE", "ROW", frozenset({"UPDATE"})),
                  ("donations", "donations_audio_guard"):
                  ("donations_audio_guard", "BEFORE", "ROW", frozenset({"UPDATE"}))},
        definers=frozenset(_P5_DEFINERS),
        fn_acls={**{n: frozenset() for n in ("realtime_outbox_state_guard", "jobs_state_guard",
                                             "donations_audio_guard", "system_alert_rearm")},
                 **{n: frozenset(_P5_RUNTIME) for n in ("realtime_emit", "job_enqueue", "system_alert_record",
                                                        "realtime_outbox_purge", "jobs_purge",
                                                        "donation_audio_replay")},
                 "system_alert_claim": frozenset({"hyperchat_alertdelivery"}),
                 "system_alert_delivered": frozenset({"hyperchat_alertdelivery"}),
                 "payment_monitor_alert": frozenset({"hyperchat_paymonitor"}),
                 "payment_monitor_heartbeat": frozenset({"hyperchat_paymonitor"}),
                 "payment_launch_readiness": frozenset({"hyperchat_app", "hyperchat_readonly"})},
        # catalog only: the verifier has no reason to read these rows (P0 §4.3)
        relations={r: {"data": False} for r in ("realtime_outbox", "jobs", "system_alerts", "payment_monitor_runs")},
        table_acls={**{r: {"hyperchat_app": ("SELECT",), "hyperchat_worker": ("SELECT",),
                           "hyperchat_readonly": ("SELECT",)} for r in ("realtime_outbox", "jobs", "system_alerts")},
                    "payment_monitor_runs": {"hyperchat_readonly": ("SELECT",)},
                    # unchanged (0054 adds a column grant only): stated because the text names donations
                    "donations": {"hyperchat_app": ("SELECT", "INSERT", "UPDATE", "DELETE"),
                                  "hyperchat_worker": ("SELECT", "INSERT", "UPDATE", "DELETE"),
                                  "hyperchat_readonly": ("SELECT",)}},
        runtime_rights={r: frozenset() for r in ("realtime_outbox", "jobs", "system_alerts", "payment_monitor_runs")},
        roles={"hyperchat_paymonitor": {"login": True, "inherit": False},
               "hyperchat_alertdelivery": {"login": True, "inherit": False}},
        column_acls={
            "realtime_outbox": frozenset((c, g, "UPDATE") for c in _P5_OUTBOX_STATE for g in _P5_RUNTIME),
            "jobs": frozenset((c, g, "UPDATE") for c in _P5_JOB_STATE for g in _P5_RUNTIME),
            "donations": frozenset((c, "hyperchat_paymonitor", "SELECT") for c in _P5_MONITOR_COLUMNS)},
        schema_usage=frozenset({"hyperchat_paymonitor", "hyperchat_alertdelivery"}),
    ),
    "0055": _delta(
        "security audit (owner 2026-12-01): donations_moderation_audit_guard (BEFORE UPDATE on donations, keyed on the "
        "runtime roles like 0053's guard): a runtime-role moderation_status change needs a matching moderation_actions "
        "audit row, so no runtime flip is silent (the 0031 credit writer keys on moderation_status); the receive and "
        "recovery definers write as the owner and are exempt. No new table, grant or role; moderation_actions and the "
        "donations ACLs are unchanged",
        functions={"donations_moderation_audit_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        # md5(prosrc) of donations_moderation_audit_guard, derived from the rendered body text (verify.py:1193), the
        # same way the 0034-0054 pins were; validated by reproducing 0053's pin from its text (test to be run on PG).
        pins={"donations_moderation_audit_guard": "f734031b9603d562dd796a3c153c67a1"},
        triggers={("donations", "donations_moderation_audit_guard"):
                  ("donations_moderation_audit_guard", "BEFORE", "ROW", frozenset({"UPDATE"}))},
        fn_acls={"donations_moderation_audit_guard": frozenset()},
    ),
    "0056": _delta(
        "security audit (Strix finding 5, owner 2026-12-01): the order_lookup redirect. razorpay_webhook_receive and "
        "donations_authenticity_guard are re-created (CREATE OR REPLACE, new pins): the webhook refuses a capture whose "
        "signed order is not the locked donation's provider_order_id, and the guard binds a runtime INSERT's amount_inr "
        "to a fetched exchange_rates row (INR = its own amount). order_lookup becomes a scoped relation (data False): "
        "its ACL is re-stated (REVOKE ALL; app SELECT/INSERT/DELETE, readonly SELECT; no runtime UPDATE, worker none) "
        "and order_lookup_delete_guard (BEFORE DELETE, runtime-only, deletes allowed only past 30 days) is bound, so "
        "the guard function, its trigger and the ACL are all verified. payment_recover_captured already checks the "
        "order both ways and is unchanged.",
        functions={"razorpay_webhook_receive": _fn("p_raw bytea, p_signature text, p_header_event_id text, "
                                                   "p_received_at timestamp with time zone, p_moderation jsonb",
                                                   "jsonb", "plpgsql", _SPT_ONLY),
                   "donations_authenticity_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
                   "order_lookup_delete_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        pins={"razorpay_webhook_receive": "e29f554da325dad91f9e1ff54b3e421a",
              "donations_authenticity_guard": "60df720d16892dda9541dae18e0d3a1a",
              "order_lookup_delete_guard": "b1b46b0801d4ec1759dec52e48e31086"},
        fn_acls={"order_lookup_delete_guard": frozenset()},
        # order_lookup is scoped from this head: the verifier checks its ACL and trigger (not its rows: data False).
        relations={"order_lookup": {"data": False}},
        table_acls={"order_lookup": {"hyperchat_app": ("SELECT", "INSERT", "DELETE"),
                                     "hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"order_lookup": frozenset({("hyperchat_app", "INSERT"), ("hyperchat_app", "DELETE")})},
        triggers={("order_lookup", "order_lookup_delete_guard"):
                  ("order_lookup_delete_guard", "BEFORE", "ROW", frozenset({"DELETE"}))},
    ),
    "0057": _delta(
        "GP v1.2 Phase 0 refresh FU-1 + F8 (owner 2026-12-01): payment_webhook_events_outcome_check gains "
        "'order_mismatch' (0056's receive wrote it, the CHECK refused it, so the redirect path rolled back its event "
        "and refund alert), and razorpay_webhook_receive is re-created (CREATE OR REPLACE, new pin): a second, "
        "different captured payment on an already-paid donation raises the captured_without_donation refund alert. "
        "The body is 0056's with that one line changed. payment_recovery_events_refusal_check also allows digits "
        "(recovery's not_a_v2_checkout refusal raised check_violation). Neither CHECK is in I10's scope; no grant, "
        "trigger or relation changes.",
        functions={"razorpay_webhook_receive": _fn("p_raw bytea, p_signature text, p_header_event_id text, "
                                                   "p_received_at timestamp with time zone, p_moderation jsonb",
                                                   "jsonb", "plpgsql", _SPT_ONLY)},
        pins={"razorpay_webhook_receive": "65f7731225e6eddd8c432bd9a7d1679b"},
    ),
    "0058": _delta(
        "Stripe payments (owner 2026-12-01): the owner-only stripe_webhook_secrets and its audit trigger, the Stripe "
        "signer and the Stripe receive definer (the second completion definer for the API; EXECUTE app only). "
        "Provider-aware CHECKs on donations and payment_webhook_events (no trigger, no grant change on a scoped "
        "table). No earlier pin changes: razorpay_webhook_receive, payment_recover_captured and the donations guard "
        "are unchanged; kyc_hmac_sha256 is already adopted (0052).",
        functions={"stripe_webhook_signer": _fn("p_raw bytea, p_header text", "jsonb", "plpgsql", _SPT_ONLY),
                   "stripe_webhook_receive": _fn("p_raw bytea, p_header text, p_received_at timestamp with time "
                                                 "zone, p_moderation jsonb", "jsonb", "plpgsql", _SPT_ONLY),
                   "stripe_webhook_secrets_audit": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        # md5(prosrc), derived from the rendered body text as the 0052-0057 pins
        pins={"stripe_webhook_signer": "7f07c71ef76ceb9c6bd8d45581750467",
              "stripe_webhook_receive": "f77ca654632a5bb59546123ccc5a9193",
              "stripe_webhook_secrets_audit": "8289418c64224b89761f6d464290a431"},
        triggers={("stripe_webhook_secrets", "stripe_webhook_secrets_audit"):
                  ("stripe_webhook_secrets_audit", "AFTER", "ROW", frozenset({"INSERT", "UPDATE", "DELETE"})),
                  ("stripe_webhook_secrets", "stripe_webhook_secrets_audit_truncate"):
                  ("stripe_webhook_secrets_audit", "AFTER", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"stripe_webhook_signer", "stripe_webhook_receive"}),
        fn_acls={"stripe_webhook_signer": frozenset({"hyperchat_app"}),
                 "stripe_webhook_receive": frozenset({"hyperchat_app"}),
                 "stripe_webhook_secrets_audit": frozenset()},
        # catalog only: the verifier runs as readonly, which may never read a secret (0052's precedent)
        relations={"stripe_webhook_secrets": {"data": False}},
        table_acls={"stripe_webhook_secrets": OWNER_ONLY},
        runtime_rights={"stripe_webhook_secrets": frozenset()},
    ),
    "0059": _delta(
        "security audit (Strix run 12, owner 2026-12-01): no runtime role deletes a donation. DELETE and TRUNCATE on "
        "donations are revoked from every runtime role and PUBLIC: a runtime DELETE of a pending donation cascaded "
        "(as the owner) through order_lookup's FK past 0056's order_lookup_delete_guard, so the order or Stripe session "
        "could be re-bound to another donation. The donations write rule follows this ACL: from this head a runtime "
        "DELETE on donations is flagged (donations_write:DELETE). The same class without a DELETE (an old pending "
        "order's lookup row, deletable after 30 days, re-pointed at a new donation claiming the order): "
        "donations_order_claim_guard (BEFORE INSERT on donations, runtime-only) refuses a provider_order_id another "
        "donation holds, and a partial UNIQUE index on V2 rows' provider_order_id (indexes are outside I10's scope).",
        functions={"donations_order_claim_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        pins={"donations_order_claim_guard": "ab10461b6a2980837941592c68328984"},  # md5(prosrc), read on PG17
        triggers={("donations", "donations_order_claim_guard"):
                  ("donations_order_claim_guard", "BEFORE", "ROW", frozenset({"INSERT"}))},
        fn_acls={"donations_order_claim_guard": frozenset()},
        table_acls={"donations": {"hyperchat_app": ("SELECT", "INSERT", "UPDATE"),
                                  "hyperchat_worker": ("SELECT", "INSERT", "UPDATE"),
                                  "hyperchat_readonly": ("SELECT",)}},
    ),
    "0060": _delta(
        "audit task T37 (owner 2026-12-02): payment_recover_captured is re-created (CREATE OR REPLACE, new pin) from "
        "0053's body with its direct realtime_outbox and jobs INSERTs replaced by calls to 0054's realtime_emit and "
        "job_enqueue, in the API's webhook-completion order. Checks, refusals, rate and the audit row are 0053's "
        "text; the payment_recovered alert and the result also say whether the writers' retention rules skipped the "
        "new-donation event or the moderator_notify job (no new alert kind); owner, search path and ACL (hyperchat_payrecovery EXECUTE only) are unchanged. No grant, "
        "trigger or relation changes.",
        functions={"payment_recover_captured": _fn("p_order_id text, p_evidence jsonb, p_operator text, p_reason "
                                                   "text, p_amount_ack text", "jsonb", "plpgsql", _SPT_ONLY)},
        pins={"payment_recover_captured": "c0e60ef5751916406bacd8a85ca7af2c"},  # md5(prosrc) of the rendered body
    ),
    "0061": no_payment_delta("T19 creator display-name edits: the streamer_name_changes audit table (append-only for "
                             "the API, nothing for the worker), not a payment relation; no function or trigger"),
    "0062": no_payment_delta("Partner Program G01: agency_applications, agencies and agency_application_events (new "
                            "tables, not TRIGGER_RELS), the agency_application_approve / _reject definers (not "
                            "pinned) and the step-up action CHECK widened; no payment object, no money column"),
    "0063": no_payment_delta("Partner Program G02: agency_accounts, agency_owner_invites and agency_sessions (new "
                             "tables, not TRIGGER_RELS; agency_sessions_guard on agency_sessions), the owner-invite "
                             "issue / accept / withdraw definers (not pinned), the step-up action CHECK widened; no "
                             "payment object"),
    "0064": no_payment_delta("Partner Program G03 / G04 email half: agency_invitations, agency_affiliations and "
                             "agency_affiliation_events (new tables, not TRIGGER_RELS), the invitation, redemption, "
                             "match and resolve functions (not pinned), the step-up action CHECK widened; no payment "
                             "object, no commission"),
    "0065": _delta(
        "T04 finding F-1 (exchange-rate writer; owner F1-1 2026-12-03): exchange_rates_record moves from hyperchat_app "
        "to the new role hyperchat_rates (LOGIN NOINHERIT, no edges, USAGE on schema public, SELECT on exchange_rates) "
        "and bounds the rates (10 % against the newest version, 15 % against the 7-day reference, publication-date "
        "rules, an empty table refused); its alerts are written by owner-only definers into system_alerts, never "
        "through system_alert_record. system_alert_record is re-created (CREATE OR REPLACE, new pin) from 0054's body "
        "without the old fetcher kinds exchange_rates_rejected / _stale / _moved; owner, search path and ACL are "
        "unchanged. The rates objects are outside I10's scope; I10 sees the new role.",
        roles={"hyperchat_rates": {"login": True, "inherit": False}},
        schema_usage=frozenset({"hyperchat_rates"}),
        functions={"system_alert_record": _fn("p_kind text, p_source text, p_code text, p_context jsonb", "uuid",
                                              "plpgsql", _SPT_ONLY)},
        pins={"system_alert_record": "f3a5ac94b82b570851dd8cfc1955d573"},  # md5(prosrc) of the rendered body
    ),
    "0066": _delta(
        "Strix finding (owner go 2026-12-03): razorpay_webhook_receive is re-created (CREATE OR REPLACE, new pin) "
        "from 0057's body with one branch added: a refund or dispute whose signed order is not the locked donation's "
        "provider_order_id is recorded as order_mismatch and files no payment_integrity_events row. "
        "order_lookup_insert_guard (BEFORE INSERT on order_lookup, runtime-only) refuses a row whose donation does not "
        "hold its order. order_lookup's ACL is unchanged; owner, search path and ACL of the receive definer too.",
        functions={"razorpay_webhook_receive": _fn("p_raw bytea, p_signature text, p_header_event_id text, "
                                                   "p_received_at timestamp with time zone, p_moderation jsonb",
                                                   "jsonb", "plpgsql", _SPT_ONLY),
                   "order_lookup_insert_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        # md5(prosrc) of the rendered bodies
        pins={"razorpay_webhook_receive": "8bbc7c0e2ded87f1793a7aea7b6327e3",
              "order_lookup_insert_guard": "0375b55a8d2b3b7e1d97193e06ec78d6"},
        fn_acls={"order_lookup_insert_guard": frozenset()},
        triggers={("order_lookup", "order_lookup_insert_guard"):
                  ("order_lookup_insert_guard", "BEFORE", "ROW", frozenset({"INSERT"}))},
    ),
    # 0067: granted provisionally (MIGRATION-QUEUE); after 0066 (on main)
    "0067": _delta(
        "shared ledger L1 (owner go 2026-12-02; OD-L1 approved 2026-12-03, PDP v1.2 Amendment A1; CR-01/05/16/17, GP "
        "refresh 07 §2: a real scoped delta): the append-only ledger_entries (no FK to donations, no trigger or grant "
        "on any PAY-15 relation) and ledger_creator_rates (L-FEE-1, Amendment A2: the rate store and its audit log, "
        "written only by the admin definer ledger_creator_rate_set (an active admin, step-up creator.fee_rate.set, "
        "EXECUTE hyperchat_app; the action CHECK widened as 0062-0064), append-only, prospective only; shipped empty, "
        "so every donation snapshots the 11 % / TDS 0 default), their guards, the two OD-L1 rule functions "
        "(V1-equivalent: creator and TDS rounded half away from zero in integer minor units, the platform the "
        "remainder; owner-only) and the two poster definers (EXECUTE hyperchat_ledger only), which read PAY-15's "
        "settled state and take no PAY-15 lock. The new role hyperchat_ledger (roles.sql, NOLOGIN NOINHERIT, no edges) "
        "holds schema USAGE; readonly SELECTs both tables (the L1-L6 checker, the rate audit trail); the verifier "
        "reads none of their rows (data False).",
        functions={"ledger_entries_append_only": _fn("", "trigger", "plpgsql", _SPT_ONLY),
                   "ledger_creator_rates_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
                   "ledger_creator_rate_set": _fn("p_streamer uuid, p_fee_bp integer, p_effective_from timestamp "
                                                  "with time zone, p_reason text, p_actor uuid",
                                                  "record", "plpgsql", _SPT_ONLY),  # RETURNS TABLE(o_result, o_rate_id)
                   "ledger_rule_creator": _fn("p_gross_minor bigint, p_fee_bp integer, p_tds_bp integer", "bigint",
                                              "plpgsql", _SPT_ONLY, volatile="i"),
                   "ledger_rule_tds": _fn("p_gross_minor bigint, p_tds_bp integer", "bigint", "plpgsql", _SPT_ONLY,
                                          volatile="i"),
                   "ledger_post_donation": _fn("p_donation uuid", "text", "plpgsql", _SPT_ONLY),
                   "ledger_post_pending": _fn("p_max integer", "jsonb", "plpgsql", _SPT_ONLY)},
        pins={"ledger_entries_append_only": "505d4775cc4212b3465dada2ac70fd95",  # md5(prosrc), read on PG15 and PG17
              "ledger_creator_rates_guard": "68e43dcb41c021cd96135e58a13d28b6",
              "ledger_creator_rate_set": "576aca92204b880a68fdd8b735b09220",
              "ledger_rule_creator": "2e09af70a589cdaa7562087d7bb7c967",
              "ledger_rule_tds": "b7ea05db87380f52bba8ff1e75cd1b05",
              "ledger_post_donation": "7d3f69c50d816b3474b437ee40b401c2",
              "ledger_post_pending": "8382afe4f18c77b0117367cba5bc7e97"},
        triggers={**{(t, f"{t}_append_only"): ("ledger_entries_append_only", "BEFORE", "ROW",
                                                frozenset({"UPDATE", "DELETE"}))
                     for t in ("ledger_entries", "ledger_creator_rates")},
                  **{(t, f"{t}_append_only_truncate"): ("ledger_entries_append_only", "BEFORE", "STATEMENT",
                                                         frozenset({"TRUNCATE"}))
                     for t in ("ledger_entries", "ledger_creator_rates")},
                  ("ledger_creator_rates", "ledger_creator_rates_guard"):
                  ("ledger_creator_rates_guard", "BEFORE", "ROW", frozenset({"INSERT"}))},
        definers=frozenset({"ledger_post_donation", "ledger_post_pending", "ledger_creator_rate_set"}),
        fn_acls={**{n: frozenset() for n in ("ledger_entries_append_only", "ledger_creator_rates_guard",
                                             "ledger_rule_creator", "ledger_rule_tds")},
                 "ledger_creator_rate_set": frozenset({"hyperchat_app"}),
                 "ledger_post_donation": frozenset({"hyperchat_ledger"}),
                 "ledger_post_pending": frozenset({"hyperchat_ledger"})},
        relations={t: {"data": False} for t in ("ledger_entries", "ledger_creator_rates")},
        table_acls={t: {"hyperchat_readonly": ("SELECT",)} for t in ("ledger_entries", "ledger_creator_rates")},
        runtime_rights={t: frozenset() for t in ("ledger_entries", "ledger_creator_rates")},
        roles={"hyperchat_ledger": {"login": False, "inherit": False}},
        schema_usage=frozenset({"hyperchat_ledger"}),
    ),
    "0068": no_payment_delta("Partner Program: agency_commission_rates and agency_commission_policy (new tables, not "
                             "TRIGGER_RELS; an UPDATE-refusing trigger), the rate set / lookup / platform-share "
                             "functions (not pinned), the step-up action CHECK widened; stores a negotiated rate "
                             "only, nothing accrues or posts"),
    "0069": _delta(
        "F8, monitor half (T-GP-12; owner go 2026-12-04): payment_monitor_alert is re-created (CREATE OR REPLACE, new "
        "pin) from 0054's body with one condition changed: a capture is suppressed only when it IS the success "
        "payment of a donation (provider_payment_id), never because its order is paid, so a second, different capture "
        "on a paid order is alerted. Signature, owner, search path and ACL (hyperchat_paymonitor only) unchanged.",
        functions={"payment_monitor_alert": _fn("p_order_id text, p_payment_id text, p_account text", "uuid",
                                                "plpgsql", _SPT_ONLY)},
        pins={"payment_monitor_alert": "d205213f42a1c7a448805b473a3f8e41"},  # md5(prosrc) of the rendered body
    ),
    "0070": no_payment_delta("Partner Program: partnership termination and agency closure (agency_affiliations "
                             "state 'terminated' and its columns, agency_status_events, the terminate / close "
                             "definers, finality triggers on agency_affiliations and agencies and a session-insert "
                             "guard on agency_sessions (none TRIGGER_RELS, not pinned), agency_commission_rate_at ends "
                             "at termination, the step-up action CHECK widened); nothing accrues or posts"),
    "0071": _delta(
        "Stripe reversals stage A (owner 2026-12-02, narrowed 2026-12-04; migration 0071): Stripe refund and "
        "dispute evidence in payment_integrity_events (provider-conditional CHECKs, outside I10's scope), the new "
        "IMMUTABLE stripe_integrity_parse (EXECUTE nobody), stripe_webhook_receive re-created with the refund / "
        "dispute branch and pending-evidence adoption, donation_accounting_core re-created (a Stripe donation is "
        "refunds-only; owner-operation totals events through realtime_emit, T04 F-3) and payment_accounting_revert "
        "re-created (realtime_emit). Signatures, owners, search paths and ACLs unchanged. payment_integrity_current "
        "ranks Stripe rows by Stripe's lattice (the verifier's replica follows: _RANKED, _rank_key, ref_states). The "
        "new payment_integrity_pending (owner, append-only, readonly SELECT) holds no money and is outside I10's scope.",
        functions={"stripe_integrity_parse": _fn("p_raw bytea", "jsonb", "plpgsql", _SPT_ONLY, volatile="i")},
        pins={"stripe_integrity_parse": "b99b9e73e317ef8babf1c9cd7eaf63ae",  # md5(prosrc) of the rendered bodies
              "stripe_webhook_receive": "f31ffb7308f58bf26cffe9cc1c652bfc",
              "donation_accounting_core": "344c080272fd6ffda754413dcfc4579a",
              "payment_accounting_revert": "3ba0ab91f3b912b742a1fc88ec0d6b5a"},
        fn_acls={"stripe_integrity_parse": frozenset()},
    ),
    "0072": _delta(
        "shared ledger L2 (coordinator 2026-12-04): functions only, owner-only, no grant, nothing of PAY-15 or 0067 "
        "replaced. ledger_reversal_state is the commission reversal seam (it takes the ledger poster's advisory lock "
        "and reads only the donation-share rows of ledger_entries); ledger_holdback_apply (OD-L2), "
        "ledger_carry_forward (OD-L3), ledger_adjustment_post (L-ADJ-1) and ledger_settlement_record (G2) refuse "
        "every call (open owner decisions and gates) and write nothing.",
        functions={"ledger_reversal_state": _fn("p_donation uuid", "record", "plpgsql", _SPT_ONLY),  # RETURNS TABLE
                   "ledger_holdback_apply": _fn("p_donation uuid, p_amount_minor bigint", "void", "plpgsql",
                                                _SPT_ONLY),
                   "ledger_carry_forward": _fn("p_streamer uuid, p_shortfall_minor bigint", "void", "plpgsql",
                                               _SPT_ONLY),
                   "ledger_adjustment_post": _fn("p_streamer uuid, p_amount_minor bigint, p_reason text", "void",
                                                 "plpgsql", _SPT_ONLY),
                   "ledger_settlement_record": _fn("p_donation uuid, p_settlement_ref text", "void", "plpgsql",
                                                   _SPT_ONLY)},
        pins={"ledger_reversal_state": "3060bfb773e93a2eaf68464675db55db",  # md5(prosrc), read on PG17
              "ledger_holdback_apply": "cdafa8b677f907cace378198a1e29081",
              "ledger_carry_forward": "f0660f00735cbe371e692b8f8f05ca1d",
              "ledger_adjustment_post": "ea7b8b5ee30e534778e0bbb64736aa3a",
              "ledger_settlement_record": "90bc8ab452def5d3135b7df7c83a6948"},
        fn_acls={n: frozenset() for n in ("ledger_reversal_state", "ledger_holdback_apply", "ledger_carry_forward",
                                          "ledger_adjustment_post", "ledger_settlement_record")},
    ),
    "0073": _delta(
        "Partner Program commission accrual (coordinator go 2026-12-04; shadow, fail-closed): two sibling poster "
        "definers (EXECUTE hyperchat_ledger only, the 0067 poster's advisory lock key, no PAY-15 lock) that write one "
        "agency_commission_accrued / commission ledger entry per recognized, unreversed donation at min(agency rate, "
        "snapshotted creator fee), capped at its platform share, and the append-only agency_commission_accruals "
        "(guarded by 0067's ledger_entries_append_only, readonly SELECT only); the 0067 posters are unchanged; the "
        "verifier reads none of its rows (data False).",
        functions={"agency_commission_post": _fn("p_donation uuid", "text", "plpgsql", _SPT_ONLY),
                   "agency_commission_post_pending": _fn("p_max integer", "jsonb", "plpgsql", _SPT_ONLY)},
        pins={"agency_commission_post": "a23d63a524eec4b1a8ff75a83956d4a3",  # md5(prosrc)
              "agency_commission_post_pending": "9595d4f6b87bd45c0abb176f6398bfbb"},
        triggers={("agency_commission_accruals", "agency_commission_accruals_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("agency_commission_accruals", "agency_commission_accruals_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"agency_commission_post", "agency_commission_post_pending"}),
        fn_acls={"agency_commission_post": frozenset({"hyperchat_ledger"}),
                 "agency_commission_post_pending": frozenset({"hyperchat_ledger"})},
        relations={"agency_commission_accruals": {"data": False}},
        table_acls={"agency_commission_accruals": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"agency_commission_accruals": frozenset()},
    ),
    "0074": no_payment_delta("Partner Program invoicing (coordinator go 2026-12-04; fail-closed, nothing payable): "
                             "agency_invoice_thresholds, agency_commission_eligibility, agency_payee_verifications, "
                             "agency_invoices and agency_invoice_events (new tables, not TRIGGER_RELS; append-only "
                             "via 0067's ledger_entries_append_only, unchanged, and an invoice transition guard), the "
                             "threshold / submit / decide / balance definers (not pinned; they read ledger_entries "
                             "and agency_commission_accruals, never write them), the step-up action CHECK widened"),
    "0075": _delta(
        "shared ledger W5, payout architecture SHADOW ONLY (owner approval 2026-12-05: OD-L2, OD-L3, L-ADJ-1, "
        "L-WAIVE-1, OD-7; P-8): five append-only tables (0067's ledger_entries_append_only, unchanged; readonly SELECT "
        "only; the verifier reads none of their rows), the owner-only figures and adjustment functions, the adjustment "
        "insert guard, and ledger_payout_shadow_build (SECURITY DEFINER, EXECUTE hyperchat_ledger only), which writes a "
        "draft shadow instruction or a blocked row plus a critical system_alerts row. Nothing of PAY-15, 0067 or 0072 "
        "is replaced; the 0072 seams keep refusing.",
        functions={"ledger_payout_figures": _fn("p_streamer uuid, p_as_of timestamp with time zone", "record", "sql",
                                                _SPT_ONLY, volatile="s"),  # RETURNS TABLE
                   "ledger_payout_shadow_build": _fn("p_streamer uuid, p_as_of timestamp with time zone", "record",
                                                     "plpgsql", _SPT_ONLY),
                   "ledger_shadow_adjustment_record": _fn(
                       "p_streamer uuid, p_kind text, p_amount_inr_paise bigint, p_reason text, p_evidence_ref text, "
                       "p_evidence_sha256 text, p_actor uuid, p_approval_ref text", "record", "plpgsql", _SPT_ONLY),
                   "ledger_adjustments_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        pins={"ledger_payout_figures": "ca27ff02290e23530655415f941609c5",  # md5(prosrc), read on PG17
              "ledger_payout_shadow_build": "6bbbdb9fa15aa02e9ccb3e0765a804d8",
              "ledger_shadow_adjustment_record": "bcb9cc087f0098921f1409975c57035a",
              "ledger_adjustments_guard": "6e22257b5a6001d911f0d80dcba5db0b"},
        triggers={**{(t, f"{t}_append_only{x}"): ("ledger_entries_append_only", "BEFORE", level, events)
                     for t in _W5_TABLES
                     for x, level, events in (("", "ROW", frozenset({"UPDATE", "DELETE"})),
                                              ("_truncate", "STATEMENT", frozenset({"TRUNCATE"})))},
                  ("ledger_adjustments", "ledger_adjustments_guard"):
                  ("ledger_adjustments_guard", "BEFORE", "ROW", frozenset({"INSERT"}))},
        definers=frozenset({"ledger_payout_shadow_build"}),
        fn_acls={"ledger_payout_figures": frozenset(), "ledger_payout_shadow_build": frozenset({"hyperchat_ledger"}),
                 "ledger_shadow_adjustment_record": frozenset(), "ledger_adjustments_guard": frozenset()},
        relations={t: {"data": False} for t in _W5_TABLES},
        table_acls={t: {"hyperchat_readonly": ("SELECT",)} for t in _W5_TABLES},
        runtime_rights={t: frozenset() for t in _W5_TABLES},
    ),
    "0076": _delta(
        "W1 donation intents and payment attempts (Stripe and shared-ledger register 2026-12-05, P-1 amended): "
        "donation_intents (the routing record, OD-S01-3 a; app SELECT / INSERT, readonly SELECT; data not read), "
        "donations.intent_id / attempt_finality / card_country with one-open and one-paid partial unique indexes, the "
        "donations_intent_guard trigger (OD-R1: no Stripe attempt for an India-routed or unknown-country intent; the "
        "attempt columns frozen for the runtime roles), donation_intent_sibling_paid (EXECUTE nobody; the intent lock), "
        "payment_attempt_mark_final (EXECUTE app; finality needs the signed checkout.session.expired event), "
        "donation_intents_purge_ip (EXECUTE app and worker, as jobs_purge) and both receive definers re-created with "
        "one branch: a capture of an intent whose other attempt is paid is 'duplicate_intent_capture' (recorded, "
        "never credited, refund alert as a mismatch; OD-A3 a). Signatures, owners, search paths and ACLs of the "
        "receive definers unchanged; the payment_refund_queue view reads system_alerts, payment_integrity_current and "
        "payment_refund_confirmations (append-only, 0029's evidence guard; readonly SELECT; written only by "
        "payment_refund_confirm, EXECUTE app, from the admin route: an active admin, a queued payment, pay_ or pi_).",
        functions={"donations_intent_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
                   "donation_intent_sibling_paid": _fn("p_donation uuid", "boolean", "plpgsql", _SPT_ONLY),
                   "payment_attempt_mark_final": _fn("p_order_id text, p_provider jsonb", "text", "plpgsql",
                                                     _SPT_ONLY),
                   "donation_intents_purge_ip": _fn("p_dry_run boolean", "bigint", "plpgsql", _SPT_ONLY),
                   "payment_refund_confirm": _fn("p_payment_id text, p_reason text, p_reference text, p_actor uuid",
                                                 "record", "plpgsql", _SPT_ONLY)},  # RETURNS TABLE(o_result, ...)
        pins={"donations_intent_guard": "bd2116d3565de67983957c2b866ed50c",  # md5(prosrc), read on PG17
              "donation_intent_sibling_paid": "5e0d254e3d3b2c395b56643b38901e0a",
              "payment_attempt_mark_final": "98a0c1e5835e6405c02958ab5684e812",
              "donation_intents_purge_ip": "de5e5d6431f81c0270db4c25881c2cd3",
              "razorpay_webhook_receive": "be0b7eb31b3d028e0643d136289edf00",
              "stripe_webhook_receive": "b5b88f5c0f6383d63d0fef7ee7507d10",
              "payment_refund_confirm": "12ab903027c8a366496db66ddc255017"},
        triggers={("donations", "donations_intent_guard"):
                  ("donations_intent_guard", "BEFORE", "ROW", frozenset({"INSERT", "UPDATE"})),
                  ("payment_refund_confirmations", "payment_refund_confirmations_guard"):
                  ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("payment_refund_confirmations", "payment_refund_confirmations_guard_truncate"):
                  ("payment_evidence_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"payment_attempt_mark_final", "donation_intents_purge_ip", "payment_refund_confirm"}),
        fn_acls={"donations_intent_guard": frozenset(), "donation_intent_sibling_paid": frozenset(),
                 "payment_attempt_mark_final": frozenset({"hyperchat_app"}),
                 "donation_intents_purge_ip": frozenset({"hyperchat_app", "hyperchat_worker"}),
                 "payment_refund_confirm": frozenset({"hyperchat_app"})},
        relations={"donation_intents": {"data": False}, "payment_refund_confirmations": {"data": False}},
        table_acls={"donation_intents": {"hyperchat_app": ("SELECT", "INSERT"), "hyperchat_readonly": ("SELECT",)},
                    "payment_refund_confirmations": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"donation_intents": frozenset({("hyperchat_app", "SELECT"), ("hyperchat_app", "INSERT")}),
                        "payment_refund_confirmations": frozenset()},
    ),
    "0077": _delta(
        "Partner Program invoice PDF gate (owner decision D2 2026-12-05; nothing payable): the new role "
        "hyperchat_invoice_scan (LOGIN NOINHERIT, no edges, USAGE on schema public, no table access) with EXECUTE on "
        "agency_invoice_scan_next / _result only, the append-only agency_invoice_document_scans (new table, not "
        "TRIGGER_RELS) and agency_invoices_guard re-rendered from 0074 with one rule changed ('rejected', final). The "
        "invoice objects are outside I10's scope; I10 sees the new role.",
        roles={"hyperchat_invoice_scan": {"login": True, "inherit": False}},
        schema_usage=frozenset({"hyperchat_invoice_scan"}),
    ),
    "0078": no_payment_delta("Partner Program signups wiring (CR-07; owner OD-P1, OD-P2, OD-P6 2026-12-05): "
                             "agency_signup_context (new table, closed to the runtime roles, not TRIGGER_RELS), four "
                             "partner definers for app, an AFTER trigger on agency_affiliations that rejects a refused "
                             "invitee's still-submitted application, app's EXECUTE on agency_invitation_redeem revoked; "
                             "no payment object, no commission"),
    "0079": no_payment_delta("Partner Program agency owner password reset: agency_password_reset_tokens (new table, "
                             "closed to the runtime roles, not TRIGGER_RELS) and two definers for hyperchat_auth "
                             "(issue, redeem: password, link burn, agency session revocation); no payment object"),
    "0080": no_payment_delta("Partner Program suspension, reinstatement, OD-P5 for-cause holds, owner decisions and hold "
                             "lifts: four append-only partner tables (not TRIGGER_RELS), partner definers and the "
                             "shared portal access rule; redraws partner functions only (agency_close, "
                             "agency_affiliation_terminate, the agency session trigger, agency_invoice_balance / "
                             "_submit / _decide / _threshold_set, the agency reset); the pinned commission poster and "
                             "every payment object untouched; no commission is cancelled or paid"),
    "0081": no_payment_delta("Partner Program margins (OD-P8): the 1100 bp ceiling on agency_commission_policy, three "
                             "append-only partner tables (cost inputs, loss approvals, rate margins; not TRIGGER_RELS), "
                             "read-only margin definers over the ledger, and agency_commission_rate_set redrawn; the "
                             "pinned commission poster, agency_commission_rate_at and every ledger and payment object "
                             "untouched; no rate is rewritten"),
    "0082": no_payment_delta("PAN identity matching, prepared and disabled (OD-P9; owner 2026-12-08): four KYC tables "
                             "closed to every runtime role (policy, fingerprints, match cases, resolutions; not "
                             "TRIGGER_RELS), three app definers (record, resolve, the case list) and the owner-only "
                             "agency_identity_verdict; the step-up action CHECK widened; no existing definer redrawn, "
                             "no account, payout, ledger or payment object changed"),
    "0083": _delta(
        "shared ledger W7, Stripe shadow postings (NEW-L1, owner approval 2026-12-05): two sibling poster definers "
        "(EXECUTE hyperchat_ledger only; 0067's poster body with the scope swapped to paid Stripe attempts of a W1 "
        "intent, the provisional conversion proved against exchange_rates, the same advisory lock and no PAY-15 lock), "
        "the append-only ledger_fx_provisional (0067's ledger_entries_append_only, unchanged; readonly SELECT only; the "
        "verifier reads none of its rows), the owner-only ledger_fx_unsettled (L-FX-1: the payout path must block on it); "
        "ledger_entries CHECKs widened to Stripe and the unwritten fx_settlement_adjustment kind (signed INR only). Nothing of PAY-15, 0067, 0072, 0073 or 0075 is replaced.",
        functions={"ledger_post_stripe_donation": _fn("p_donation uuid", "text", "plpgsql", _SPT_ONLY),
                   "ledger_post_stripe_pending": _fn("p_max integer", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_fx_unsettled": _fn("p_streamer uuid, p_as_of timestamp with time zone", "record", "sql",
                                              _SPT_ONLY, volatile="s")},  # RETURNS TABLE
        pins={"ledger_post_stripe_donation": "0616594b76c3a769131963953a208d51",  # md5(prosrc), PG15 = PG17
              "ledger_post_stripe_pending": "3203277f46cd7a7e1c5c9b0b30693804",
              "ledger_fx_unsettled": "05da1dbed970e3e03bf1cfed41345ace"},
        triggers={("ledger_fx_provisional", "ledger_fx_provisional_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_fx_provisional", "ledger_fx_provisional_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"ledger_post_stripe_donation", "ledger_post_stripe_pending"}),
        fn_acls={"ledger_post_stripe_donation": frozenset({"hyperchat_ledger"}),
                 "ledger_post_stripe_pending": frozenset({"hyperchat_ledger"}),
                 "ledger_fx_unsettled": frozenset()},
        relations={"ledger_fx_provisional": {"data": False}},
        table_acls={"ledger_fx_provisional": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"ledger_fx_provisional": frozenset()},
    ),
    "0084": _delta(
        "W4 B reversal alerts and the fail-closed payout clearance (OD-5, owner 2026-12-06; OD-7, OD-8 (a), "
        "OD-S01-2): payment_payout_block_rows (the derived payout blocks; EXECUTE readonly, ledger, app for the "
        "OD-7 sweep) and its view payment_payout_blocks, payment_payout_gate (per provider; EXECUTE readonly, "
        "ledger, paymonitor), payment_payout_clearances (append-only, 0034's guard; readonly SELECT) written only by "
        "payment_payout_clearance_issue (EXECUTE ledger) and checked by payment_payout_clearance_check (readonly, "
        "ledger), payment_accounting_settle_failed (EXECUTE app: the OD-7 alert after a settle savepoint rollback) "
        "payment_reversal_monitor and payment_reversal_monitor_failed (EXECUTE paymonitor: the reversal alerts of "
        "both providers and its own run record, payment_reversal_monitor_runs, readonly SELECT; never the capture "
        "monitor's run, so checkout readiness is unchanged), payment_evidence_mismatch_resolutions (append-only, "
        "owner INSERT only, readonly SELECT: an unresolved mismatch webhook event closes its provider's gate) and "
        "payout_blocks_in_force (EXECUTE owner only: the payout build's predicate). Nothing evaluates, "
        "applies, pays or re-renders a receive definer; no PAY-15 pin moves.",
        functions={"payment_payout_block_rows": _fn("", "record", "sql", _SPT_ONLY, volatile="s"),
                   "payment_payout_gate": _fn("", "record", "plpgsql", _SPT_ONLY, volatile="s"),
                   "payment_payout_clearance_issue": _fn(
                       "p_from timestamp with time zone, p_to timestamp with time zone, p_valid_for interval",
                       "record", "plpgsql", _SPT_ONLY),
                   "payment_payout_clearance_check": _fn("p_id uuid, p_sha256 text", "record", "plpgsql", _SPT_ONLY,
                                                         volatile="s"),
                   "payment_accounting_settle_failed": _fn("p_donation uuid, p_sqlstate text", "boolean", "plpgsql",
                                                           _SPT_ONLY),
                   "payment_reversal_monitor": _fn("p_refund_threshold_inr_paise bigint", "jsonb", "plpgsql",
                                                   _SPT_ONLY),
                   "payment_reversal_monitor_failed": _fn("p_error text", "boolean", "plpgsql", _SPT_ONLY),
                   "payout_blocks_in_force": _fn("p_streamer uuid, p_as_of timestamp with time zone", "record",
                                                 "plpgsql", _SPT_ONLY, volatile="s")},
        pins={"payment_payout_block_rows": "7854f12f2ab207cfc243783977bd247e", "payment_payout_gate": "3b58c0ae822bd5ee1c1c4e8645c46e82",  # md5(prosrc), read on PG17
              "payment_payout_clearance_issue": "6d3115561ce49e5ec303d7c84b48e893", "payment_payout_clearance_check": "993b4790227897b5ea68cc9ff709c2a7",
              "payment_reversal_monitor_failed": "e529c363916b870356a36b5ff3b7fb1d", "payout_blocks_in_force": "61d732279cea40da692158df23e1bc2f",
              "payment_accounting_settle_failed": "f890f38f126c895a3ad371367797cdcd", "payment_reversal_monitor": "5eae5a7cb899b94eaada461503710db3"},
        triggers={("payment_payout_clearances", "payment_payout_clearances_guard"):
                  ("payment_accounting_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("payment_payout_clearances", "payment_payout_clearances_guard_truncate"):
                  ("payment_accounting_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("payment_evidence_mismatch_resolutions", "payment_evidence_mismatch_resolutions_guard"):
                  ("payment_accounting_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("payment_evidence_mismatch_resolutions", "payment_evidence_mismatch_resolutions_guard_truncate"):
                  ("payment_accounting_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset(_W4B_FNS),
        fn_acls={"payment_payout_block_rows": frozenset({"hyperchat_readonly", "hyperchat_ledger", "hyperchat_app"}),
                 "payment_payout_gate": frozenset({"hyperchat_readonly", "hyperchat_ledger", "hyperchat_paymonitor"}),
                 "payment_payout_clearance_issue": frozenset({"hyperchat_ledger"}),
                 "payment_payout_clearance_check": frozenset({"hyperchat_readonly", "hyperchat_ledger"}),
                 "payment_accounting_settle_failed": frozenset({"hyperchat_app"}),
                 "payment_reversal_monitor": frozenset({"hyperchat_paymonitor"}),
                 "payment_reversal_monitor_failed": frozenset({"hyperchat_paymonitor"}),
                 "payout_blocks_in_force": frozenset()},  # owner only: the payout build calls it
        relations={"payment_payout_clearances": {"data": False}, "payment_reversal_monitor_runs": {"data": False},
                   "payment_evidence_mismatch_resolutions": {"data": True}},  # I17 (0085) reads it
        table_acls={"payment_payout_clearances": {"hyperchat_readonly": ("SELECT",)},
                    "payment_reversal_monitor_runs": {"hyperchat_readonly": ("SELECT",)},
                    "payment_evidence_mismatch_resolutions": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"payment_payout_clearances": frozenset(), "payment_reversal_monitor_runs": frozenset(),
                        "payment_evidence_mismatch_resolutions": frozenset()},
    ),
    "0085": _delta(
        "W4 C (OD-11 (a), OD-1 for Stripe; migration 0085): the hold vocabularies gain H-BOTH and the run commands "
        "resolve-both (CHECKs, outside I10's scope); donation_accounting_core re-created from 0071's body (H-BOTH "
        "accepted only for a Stripe refund plus a lost dispute, its acknowledgement kept like a keep's, a Stripe loss "
        "counted in the charge currency, a Stripe clear reversal R or L, never both); the new owner-only "
        "payment_accounting_resolve_both (no runtime EXECUTE) releases H-BOTH within [max(R, L), min(captured, R + L)] "
        "under a scoped resolve-both run (I19). stripe_webhook_receive re-created with the charge.refunded branch: "
        "the cumulative refund snapshot goes to the new stripe_charge_snapshots (owner, append-only, readonly "
        "SELECT, never a money input; I17 reads it), parsed by the new IMMUTABLE stripe_charge_parse (EXECUTE "
        "nobody), and radar.early_fraud_warning.created alerts (C4). OD-2: payment_accounting_state gains "
        "stripe_dispute_mode, the events table its from / to columns; payment_evidence_fp, the core and "
        "payment_accounting_keep take the donation's gateway mode (Razorpay fingerprints byte-identical); the state "
        "guard allows a mode change with the state only out of off / frozen and one gateway per change (F-5); "
        "payment_accounting_set_state is replaced by one function with a trailing p_stripe_mode DEFAULT NULL. C1: "
        "payment_payout_block_rows gains the reconciliation_mismatch reason and payment_reversal_monitor its alert. "
        "Razorpay rules unchanged.",
        functions={"payment_accounting_resolve_both": _fn("p_donation uuid, p_reversed bigint, p_run bigint", "text",
                                                          "plpgsql", _SPT),
                   # OD-2: one function (the five-argument one dropped), a trailing Stripe mode DEFAULT NULL
                   "payment_accounting_set_state": _fn(
                       "p_state text, p_mode text, p_operator text, p_reason text, p_ref text, "
                       "p_stripe_mode text", "text", "plpgsql", (*_SPT, "lock_timeout=5s")),  # identity arguments
                   "stripe_charge_parse": _fn("p_raw bytea", "jsonb", "plpgsql", _SPT_ONLY, volatile="i")},
        pins={"donation_accounting_core": "e19f875a2e38ba98b0ae3d94b186a45e",
              "payment_accounting_resolve_both": "6c8cecf7fd12d52d7404bba29d459929",
              "stripe_charge_parse": "40413224e51677f7276899359f9d154c",
              "stripe_webhook_receive": "70d2df004489e71b60f85093ce15fee7",
              "payment_evidence_fp": "b77b0165a8bb101cd87d8d1d68ea87dd",
              "payment_accounting_keep": "2974fe612e5e677b75c31aaa4f6b9043",
              "payment_accounting_set_state": "4e7cf8cb7c389665bbe7e2844d1df4e7",
              "payment_accounting_state_guard": "cfe45cfb93b783eb743ab686f7a75e0a",
              "payment_payout_block_rows": "8014e57516ecdaba83e526f6a6f8d400",
              "payment_reversal_monitor": "9d9e84d6585e248f7da05dd7f3bf9cdd"},  # md5(prosrc), read on PG17
        triggers={("stripe_charge_snapshots", "stripe_charge_snapshots_guard"):
                  ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("stripe_charge_snapshots", "stripe_charge_snapshots_guard_truncate"):
                  ("payment_evidence_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"payment_accounting_resolve_both"}),
        fn_acls={"payment_accounting_resolve_both": frozenset(), "stripe_charge_parse": frozenset(),
                 "payment_accounting_set_state": frozenset()},  # owner only, as before
        relations={"stripe_charge_snapshots": {"data": True}},  # I17 reads it
        table_acls={"stripe_charge_snapshots": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"stripe_charge_snapshots": frozenset()},
    ),
    "0086": no_payment_delta("E8 creator slug immutability: streamer_slug_immutable (a plain trigger function, EXECUTE "
                             "nobody) and BEFORE UPDATE OF streamer_slug triggers on streamers and its slug-keyed "
                             "tables (soundboard, api_keys; not TRIGGER_RELS); refuses a slug change for every role"),
    "0087": _delta(
        "Ledger poster (audit 2026-12-06 6.1B; coordinator option C 2026-12-06): the new role hyperchat_ledger_poster "
        "(LOGIN NOINHERIT, no edges, USAGE on schema public, no table access) gains EXECUTE on the two pending walkers "
        "ledger_post_pending (0067) and agency_commission_post_pending (0073), next to hyperchat_ledger (still "
        "NOLOGIN, unchanged). No body, owner or search path changes; the ledger objects are outside I10's scope.",
        roles={"hyperchat_ledger_poster": {"login": True, "inherit": False}},
        schema_usage=frozenset({"hyperchat_ledger_poster"}),
        fn_acls={"ledger_post_pending": frozenset({"hyperchat_ledger", "hyperchat_ledger_poster"}),
                 "agency_commission_post_pending": frozenset({"hyperchat_ledger", "hyperchat_ledger_poster"})},
    ),
    "0088": _delta(
        "W8 and the W4 verifier gate (I20-I22, coordinator C5 2026-12-07): the verifier reads the payout-blocks view "
        "(I20's replica), payment_integrity_pending (I21, I22) and system_alerts (I21) from this head on; all three "
        "already exist (0084, 0071, 0054) with readonly SELECT.",
        functions={
            "payment_monitor_alert": _fn("p_provider text, p_order_id text, p_payment_id text, p_account text",
                                         "uuid", "plpgsql", _SPT_ONLY),
            "payment_monitor_heartbeat": _fn(
                "p_provider text, p_ok boolean, p_checked integer, p_alerted integer, p_error text, "
                "p_covered_from timestamp with time zone, p_covered_through timestamp with time zone", "bigint",
                "plpgsql", _SPT_ONLY),
            "payment_stripe_coverage": _fn("OUT anchor timestamp with time zone, OUT watermark timestamp with time zone, "
                                           "OUT gap boolean", "record", "sql", _SPT_ONLY, volatile="s"),
            "payment_reconciler_record": _fn("p_items jsonb", "integer", "plpgsql", _SPT_ONLY),
            "payment_monitor_expiry_alerts": _fn("", "integer", "plpgsql", _SPT_ONLY),
            "payment_recover_captured_stripe": _fn(
                "p_order_id text, p_evidence jsonb, p_operator text, p_reason text, p_amount_ack text", "jsonb",
                "plpgsql", _SPT_ONLY)},
        pins={"payment_launch_readiness": "7346fcfce7d141af6e70ec44e6058ffa",
              "payment_monitor_alert": "4e4ea2facf1c1a55198b17d14a92f079",
              "payment_monitor_expiry_alerts": "fce2bf28e7d28f35e9ac9a1218bf7b8b",
              "payment_monitor_heartbeat": "4f91e7f72902171dec0f9bf477932dfa",
              "payment_payout_block_rows": "4f371dd7fe8a03f61d1cf232468d4202",
              "payment_payout_gate": "af11c166bb52a129b42396a87b7064eb",
              "payment_reconciler_record": "2627169aad48fd26c7841c19c3072f5c",
              "payment_recover_captured_stripe": "6c23230629dc7977ee627643a40851f4",
              "payment_stripe_coverage": "57840401b6da46409aaa81b7f96f7da7"},  # md5(prosrc), read on PG17
        definers=frozenset({"payment_stripe_coverage", "payment_reconciler_record", "payment_monitor_expiry_alerts",
                            "payment_recover_captured_stripe"}),
        fn_acls={"payment_monitor_alert": frozenset({"hyperchat_paymonitor"}),
                 "payment_monitor_heartbeat": frozenset({"hyperchat_paymonitor"}),
                 "payment_stripe_coverage": frozenset({"hyperchat_paymonitor", "hyperchat_readonly"}),
                 "payment_reconciler_record": frozenset({"hyperchat_paymonitor"}),
                 "payment_monitor_expiry_alerts": frozenset({"hyperchat_paymonitor"}),
                 "payment_recover_captured_stripe": frozenset({"hyperchat_payrecovery"})},
        relations={"payment_payout_blocks": {"data": True}, "payment_integrity_pending": {"data": True},
                   "stripe_reconciler_findings": {"data": True}, "stripe_reconciler_resolutions": {"data": True},
                   "payment_recovery_policy": {"data": False}},
        data_reads=frozenset({"system_alerts"}),
        triggers={("payment_integrity_pending", "payment_integrity_pending_guard"):
                  ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("payment_integrity_pending", "payment_integrity_pending_guard_truncate"):
                  ("payment_evidence_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  **{(t, f"{t}_guard"): ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))
                     for t in ("stripe_reconciler_findings", "stripe_reconciler_resolutions")},
                  **{(t, f"{t}_guard_truncate"): ("payment_evidence_guard", "BEFORE", "STATEMENT",
                                                  frozenset({"TRUNCATE"}))
                     for t in ("stripe_reconciler_findings", "stripe_reconciler_resolutions")},
                  ("payment_recovery_policy", "payment_recovery_policy_guard"):
                  ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"INSERT", "DELETE"}))},
        table_acls={"payment_payout_blocks": {"hyperchat_readonly": ("SELECT",), "hyperchat_ledger": ("SELECT",)},
                    **{t: {"hyperchat_readonly": ("SELECT",)}
                       for t in ("payment_integrity_pending", "stripe_reconciler_findings",
                                 "stripe_reconciler_resolutions", "payment_recovery_policy")}},
        runtime_rights={t: frozenset() for t in ("payment_payout_blocks", "payment_integrity_pending",
                                                 "stripe_reconciler_findings", "stripe_reconciler_resolutions",
                                                 "payment_recovery_policy")},
    ),
    "0089": _delta(
        "B5 (refund-queue admin list): hyperchat_app gains SELECT, and nothing else, on the payment_refund_queue view "
        "(0076, now watched), so GET /api/v1/admin/payments/refund-queue can read it. The app keeps no privilege on "
        "payment_refund_confirmations, still written only by payment_refund_confirm (0076).",
        relations={"payment_refund_queue": {"data": False}},
        table_acls={"payment_refund_queue": {"hyperchat_app": ("SELECT",), "hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"payment_refund_queue": frozenset({("hyperchat_app", "SELECT")})},
    ),
    "0090": _delta(
        "payout path PR-A, SHADOW ONLY (P-8; audit 12-06 Ledger 9): five append-only tables (0067's "
        "ledger_entries_append_only, unchanged; readonly SELECT, app SELECT on the four batch tables, the approval "
        "policy owner-only and shipped empty; the verifier reads none of their rows), the no-backdating guard on the "
        "0075 rule and threshold tables and the policy, the owner-only account fingerprint and live re-check, the "
        "walker's three definers (EXECUTE hyperchat_ledger) and the three step-up bound admin definers (EXECUTE "
        "hyperchat_app; the actor is the claimed grant's user). Nothing of 0075 is replaced.",
        functions={"ledger_payout_config_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
                   "ledger_payout_account_fingerprint": _fn("p_streamer uuid", "record", "sql", _SPT_ONLY,
                                                            volatile="s"),
                   "ledger_payout_walk_prepare": _fn("p_as_of timestamp with time zone", "record", "plpgsql",
                                                     _SPT_ONLY),
                   "ledger_payout_walk_candidates": _fn("p_as_of timestamp with time zone", "uuid", "sql", _SPT_ONLY,
                                                        volatile="s"),  # RETURNS TABLE (one column)
                   "ledger_payout_batch_close": _fn("p_as_of timestamp with time zone", "record", "plpgsql",
                                                    _SPT_ONLY),
                   "ledger_payout_batch_problem": _fn("p_batch bigint", "text", "plpgsql", _SPT_ONLY, volatile="s"),
                   "ledger_payout_batch_approve": _fn("p_batch bigint, p_digest text", "record", "plpgsql",
                                                      _SPT_ONLY),
                   "ledger_payout_batch_reject": _fn("p_batch bigint, p_reason text", "record", "plpgsql", _SPT_ONLY),
                   "ledger_payout_manifest_build": _fn("p_batch bigint", "record", "plpgsql", _SPT_ONLY)},
        pins=_PAYOUT_BATCH_PINS,
        triggers={**{(t, f"{t}_append_only{x}"): ("ledger_entries_append_only", "BEFORE", level, events)
                     for t in _BATCH_TABLES
                     for x, level, events in (("", "ROW", frozenset({"UPDATE", "DELETE"})),
                                              ("_truncate", "STATEMENT", frozenset({"TRUNCATE"})))},
                  **{(t, f"{t}_config_guard"): ("ledger_payout_config_guard", "BEFORE", "ROW", frozenset({"INSERT"}))
                     for t in ("ledger_payout_rules", "ledger_review_thresholds", "ledger_payout_approval_policy")}},
        definers=frozenset({"ledger_payout_walk_prepare", "ledger_payout_walk_candidates", "ledger_payout_batch_close", "ledger_payout_batch_approve",
                            "ledger_payout_batch_reject", "ledger_payout_manifest_build"}),
        fn_acls={"ledger_payout_config_guard": frozenset(), "ledger_payout_account_fingerprint": frozenset(),
                 "ledger_payout_batch_problem": frozenset(),
                 "ledger_payout_walk_prepare": frozenset({"hyperchat_ledger"}),
                 "ledger_payout_walk_candidates": frozenset({"hyperchat_ledger"}),
                 "ledger_payout_batch_close": frozenset({"hyperchat_ledger"}),
                 "ledger_payout_batch_approve": frozenset({"hyperchat_app"}),
                 "ledger_payout_batch_reject": frozenset({"hyperchat_app"}),
                 "ledger_payout_manifest_build": frozenset({"hyperchat_app"})},
        relations={t: {"data": False} for t in _BATCH_TABLES},
        table_acls={t: {"hyperchat_readonly": ("SELECT",),
                        **({"hyperchat_app": ("SELECT",)} if t != "ledger_payout_approval_policy" else {})}
                    for t in _BATCH_TABLES},
        runtime_rights={t: (frozenset() if t == "ledger_payout_approval_policy"
                            else frozenset({("hyperchat_app", "SELECT")})) for t in _BATCH_TABLES},
    ),
    "0091": no_payment_delta("legal acceptance L-A: legal_document_kinds, legal_documents and legal_acceptances (new "
                             "append-only tables, not TRIGGER_RELS), the legal_status / legal_record / "
                             "legal_activation_block definers (not pinned), the streamers_legal_activation trigger "
                             "(pending to active only; streamers is not a TRIGGER_RELS relation), "
                             "onboarding_activation_block re-rendered with one clause, terms_acceptances read-only for "
                             "the runtime roles with a RESTRICT user key; no payment object"),
    "0092": _delta(
        "legal acceptance L-C: the donor's Viewer Interaction Terms confirmation recorded with the donation intent. "
        "donation_intents gains four nullable columns (all or none; a foreign key to legal_documents) and the "
        "donation_intents_viewer_terms_guard trigger (BEFORE INSERT OR UPDATE; EXECUTE nobody; no public in its "
        "search path): a new intent naming a version must name the current effective one (HCL03), the trigger stamps "
        "the registry row and the server time; without one it is refused only while the operator switch "
        "legal_viewer_terms_switch is on (HCL02); the four columns never change. No existing function is re-created; "
        "donations, the receive definers, accounting and the ledger are untouched; data not read.",
        functions={"donation_intents_viewer_terms_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        pins={"donation_intents_viewer_terms_guard": "f6878d3b830c85e46e0e81bf0b6bfe05"},  # md5(prosrc)
        triggers={("donation_intents", "donation_intents_viewer_terms_guard"):
                  ("donation_intents_viewer_terms_guard", "BEFORE", "ROW", frozenset({"INSERT", "UPDATE"}))},
        fn_acls={"donation_intents_viewer_terms_guard": frozenset()},
    ),
    "0093": _delta(
        "admin ledger reads (read only): three STABLE SECURITY DEFINER readers over the shadow "
        "ledger (summary with the payout blocks in force and 0090's exclusion, entries, FX "
        "records), each refusing a non-admin actor, EXECUTE hyperchat_app only; no table, grant, "
        "trigger or role changes, no write, and no existing ledger or payment object is replaced. The summary and the "
        "entries are pinned, their administrator check included (owner decision 2026-12-23)",
        functions={"ledger_admin_summary": _fn("p_actor uuid, p_streamer uuid", "record", "plpgsql", _SPT_ONLY,
                                               volatile="s"),
                   "ledger_admin_entries": _fn("p_actor uuid, p_streamer uuid, p_kind text, p_from timestamp with time "
                                               "zone, p_to timestamp with time zone, p_limit integer, p_offset integer",
                                               "record", "plpgsql", _SPT_ONLY, volatile="s")},
        pins={"ledger_admin_summary": "3a1e63c77382da4f73d30608ccf273de",  # md5(prosrc) of the rendered bodies
              "ledger_admin_entries": "aef55b327eed8709ca236875f9b264bd"},
        definers=frozenset({"ledger_admin_summary", "ledger_admin_entries"}),
        fn_acls={n: frozenset({"hyperchat_app"}) for n in ("ledger_admin_summary", "ledger_admin_entries")},
    ),
    "0094": _delta(
        "shared ledger item 5 PR 1, settlement records (migration 0094; coordinator-approved design r2 2026-12-09): "
        "SHADOW EVIDENCE ONLY. Eight append-only owner-owned tables (0067's ledger_entries_append_only, the owner too) and "
        "the owner's policy row, hyperchat_readonly SELECT only (the verifier reads none of their rows); five "
        "hyperchat_app definers (file import and its dry-run preview, the batch list, the receipt and reconciliation "
        "lists; the import is step-up anchored, a grant required even in draft) and nine owner-only functions (the bank-receipt "
        "entry among them: the owner records a receipt with psql, 0080's convention, and a Stripe hyperchat_control receipt "
        "is refused as arrangement_not_approved). No ledger entry, payout rule, instruction or figure is written; no payout function reads these tables; "
        "0072's refusing ledger_settlement_record seam and 0075 are untouched; no new role. All fourteen run with "
        "search_path = pg_catalog, pg_temp, every object schema-qualified; the REVOKEs cover 0088's RUNTIME and PUBLIC.",
        functions={"ledger_settlement_row_ok": _fn("e jsonb", "boolean", "plpgsql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_validate": _fn("p_provider text, p_rows jsonb", "text", "plpgsql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_diff": _fn("p_provider text, p_rows jsonb", "record", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_ready": _fn("p_provider text, p_settled boolean, p_on_hold boolean, p_status text", "boolean", "sql", _SPT_ONLY, volatile="i"),
                   "ledger_settlement_classify": _fn("p_provider text, p_kind text, p_payment_id text, p_currency text, p_gross bigint, p_ready boolean", "record", "plpgsql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_rematch": _fn("p_batch bigint, p_settlements bigint[]", "integer", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_reconcile": _fn("p_provider text, p_ref text", "integer", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_status": _fn("p_streamer uuid, p_as_of timestamp with time zone", "record", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_import": _fn("p_provider text, p_label text, p_sha256 text, p_size bigint, p_format text, p_unit text, p_rows jsonb", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_preview": _fn("p_actor uuid, p_provider text, p_sha256 text, p_rows jsonb", "jsonb", "plpgsql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_batches_list": _fn("", "record", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_receipt_record": _fn("p_provider text, p_stage text, p_settlement_ref text, p_reference text, p_currency text, p_amount bigint, p_received_on date, p_last4 text, p_note text, p_supersedes bigint", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_receipts_list": _fn("", "record", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_reconciliations_list": _fn("p_provider text, p_open_only boolean", "record", "sql", _SPT_ONLY, volatile="s")},
        pins={"ledger_settlement_row_ok": "91861d802cc5f77204389319652a8185",
              "ledger_settlement_validate": "11fb855f91d8528f7c5fccb885f39d62",
              "ledger_settlement_diff": "ca8b30970401d6e52af433e61894b3e8",
              "ledger_settlement_ready": "79878e70dd9cca29c4af5e0c82fa0925",
              "ledger_settlement_classify": "0672f078bb6d97f1a9f12746a77f5c97",
              "ledger_settlement_rematch": "2fef3599957d858397eb0c37cdc562bd",
              "ledger_settlement_reconcile": "8a778a05d65b1155974a351f9c9a7db3",
              "ledger_settlement_status": "05ae9a5d9d3c589064d6284e423f38f7",
              "ledger_settlement_import": "fbb8afadbc56aa3dfe112f941f055245",
              "ledger_settlement_preview": "6a72e130e2da352c6a42e3ce2a5e5e51",
              "ledger_settlement_batches_list": "870f32b2acbd8a31a4a41d61b7a93bce",
              "ledger_settlement_receipt_record": "1fb2d38e939e23a9b8b781b8a2554460",
              "ledger_settlement_receipts_list": "83ac4ccac1a73dcfc6bbf4d1c96ab3d3",
              "ledger_settlement_reconciliations_list": "ed01b08c698d75e561be8e75941c1bee"},  # md5(prosrc), PG15 = PG17
        triggers={("ledger_settlement_batches", "ledger_settlement_batches_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_batches", "ledger_settlement_batches_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlements", "ledger_settlements_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlements", "ledger_settlements_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlement_states", "ledger_settlement_states_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_states", "ledger_settlement_states_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlement_lines", "ledger_settlement_lines_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_lines", "ledger_settlement_lines_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlement_line_states", "ledger_settlement_line_states_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_line_states", "ledger_settlement_line_states_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlement_matches", "ledger_settlement_matches_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_matches", "ledger_settlement_matches_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlement_receipts", "ledger_settlement_receipts_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_receipts", "ledger_settlement_receipts_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlement_reconciliations", "ledger_settlement_reconciliations_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_reconciliations", "ledger_settlement_reconciliations_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"ledger_settlement_batches_list", "ledger_settlement_import", "ledger_settlement_preview", "ledger_settlement_receipts_list", "ledger_settlement_reconciliations_list"}),
        fn_acls={"ledger_settlement_row_ok": frozenset(),
                 "ledger_settlement_validate": frozenset(),
                 "ledger_settlement_diff": frozenset(),
                 "ledger_settlement_ready": frozenset(),
                 "ledger_settlement_classify": frozenset(),
                 "ledger_settlement_rematch": frozenset(),
                 "ledger_settlement_reconcile": frozenset(),
                 "ledger_settlement_status": frozenset(),
                 "ledger_settlement_import": frozenset({"hyperchat_app"}),
                 "ledger_settlement_preview": frozenset({"hyperchat_app"}),
                 "ledger_settlement_batches_list": frozenset({"hyperchat_app"}),
                 "ledger_settlement_receipt_record": frozenset(),
                 "ledger_settlement_receipts_list": frozenset({"hyperchat_app"}),
                 "ledger_settlement_reconciliations_list": frozenset({"hyperchat_app"})},
        relations={"ledger_settlement_batches": {"data": False}, "ledger_settlements": {"data": False}, "ledger_settlement_states": {"data": False}, "ledger_settlement_lines": {"data": False}, "ledger_settlement_line_states": {"data": False}, "ledger_settlement_matches": {"data": False}, "ledger_settlement_receipts": {"data": False}, "ledger_settlement_reconciliations": {"data": False}, "ledger_settlement_policy": {"data": False}},
        table_acls={"ledger_settlement_batches": {"hyperchat_readonly": ("SELECT",)},
                      "ledger_settlements": {"hyperchat_readonly": ("SELECT",)},
                      "ledger_settlement_states": {"hyperchat_readonly": ("SELECT",)},
                      "ledger_settlement_lines": {"hyperchat_readonly": ("SELECT",)},
                      "ledger_settlement_line_states": {"hyperchat_readonly": ("SELECT",)},
                      "ledger_settlement_matches": {"hyperchat_readonly": ("SELECT",)},
                      "ledger_settlement_receipts": {"hyperchat_readonly": ("SELECT",)},
                      "ledger_settlement_reconciliations": {"hyperchat_readonly": ("SELECT",)},
                      "ledger_settlement_policy": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"ledger_settlement_batches": frozenset(),
                        "ledger_settlements": frozenset(),
                        "ledger_settlement_states": frozenset(),
                        "ledger_settlement_lines": frozenset(),
                        "ledger_settlement_line_states": frozenset(),
                        "ledger_settlement_matches": frozenset(),
                        "ledger_settlement_receipts": frozenset(),
                        "ledger_settlement_reconciliations": frozenset(),
                        "ledger_settlement_policy": frozenset()},
    ),
    "0095": no_payment_delta("P4 administrator MFA enforcement activation (owner approval for the mechanism: "
                             "2026-12-09 P4 scope; migration 0095 on 0094): public.stepup_enforcement_activate, an "
                             "owner-only SECURITY INVOKER with search_path = pg_catalog, pg_temp, EXECUTE revoked from "
                             "0088's RUNTIME and PUBLIC (self-checked); it does not activate enforcement. No payment "
                             "object, no PAY-15 pin and no trigger is touched"),
    "0096": _delta(
        "M-LB1 (0096; owner condition 2026-12-13, activation default OFF): the append-only owner switch "
        "ledger_stripe_posting_switch (0067's ledger_entries_append_only, the owner too; no row = off, the migration "
        "inserts none; no runtime role reads it), its only writer ledger_set_stripe_posting (SECURITY DEFINER, EXECUTE "
        "the owner only; refuses a blank approval reference and switching on without a stripe payout rule) and the "
        "gated walker ledger_post_stripe_pending_gated (SECURITY DEFINER, EXECUTE hyperchat_ledger_poster only: "
        "{\"disabled\": 0} while off, 0083's ledger_post_stripe_pending while on). 0083's walker keeps EXECUTE "
        "hyperchat_ledger only; nothing existing is replaced or re-granted.",
        functions={"ledger_set_stripe_posting": _fn("p_on boolean, p_operator text, p_approval_reference text, "
                                                    "p_reason text", "boolean", "plpgsql", _SPT_ONLY),
                   "ledger_post_stripe_pending_gated": _fn("p_max integer", "jsonb", "plpgsql", _SPT_ONLY)},
        pins={"ledger_set_stripe_posting": "bd95f54b07944cbcc8bb1ffa8b9b6d33",  # md5(prosrc), PostgreSQL 17
              "ledger_post_stripe_pending_gated": "877a573b52982eae3427e857a96887fc"},
        triggers={("ledger_stripe_posting_switch", "ledger_stripe_posting_switch_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_stripe_posting_switch", "ledger_stripe_posting_switch_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"ledger_set_stripe_posting", "ledger_post_stripe_pending_gated"}),
        fn_acls={"ledger_set_stripe_posting": frozenset(),
                 "ledger_post_stripe_pending_gated": frozenset({"hyperchat_ledger_poster"})},
        relations={"ledger_stripe_posting_switch": {"data": False}},
        table_acls={"ledger_stripe_posting_switch": OWNER_ONLY},
        runtime_rights={"ledger_stripe_posting_switch": frozenset()},
    ),
    "0097": _delta(
        "payout path PR-B, EXPORT ONLY (nothing is paid or executed; owner 12-09): two append-only tables "
        "(0067's ledger_entries_append_only; readonly SELECT, app SELECT on the deliveries only: no runtime role "
        "reads the export body), the one step-up bound export definer (EXECUTE hyperchat_app; the actor is the "
        "claimed grant's user, who must be the recorded owner account), and ledger_payout_batch_problem replaced by "
        "its two-argument form (the one-argument signature is dropped) with approve, manifest, reject and "
        "walk_prepare re-rendered from 0090 (call site, terminal-event list and expiry clock; reject owner-only, owner decision 12-13); the owner-only "
        "ledger_payout_batch_payment_block refuses every step while 0084's gate is closed or a block is in force. "
        "L2 fence (owner 12-13): the statement trigger payout_source_fence (payout lock SHARED) on every block, gate "
        "and figures source table, and the owner-only ledger_payout_lock (EXCLUSIVE, READ COMMITTED only, bounded "
        "wait) that every payout action calls first. LB-0090: ledger_payout_batch_close re-rendered from 0090 refuses "
        "while no gate is open and excludes a creator with a block in force (its instruction voided).",
        functions={"ledger_payout_batch_problem": _fn("p_batch bigint, p_for text", "text", "plpgsql", _SPT_ONLY,
                                                      volatile="s"),
                   "ledger_payout_batch_payment_block": _fn("p_batch bigint", "text", "plpgsql", _SPT_ONLY,
                                                            volatile="s"),
                   "ledger_payout_export_batch": _fn("p_batch bigint", "record", "plpgsql", _SPT_ONLY),
                   "ledger_payout_lock": _fn("p_max_skew interval", "void", "plpgsql", _SPT_ONLY),
                   "payout_source_fence": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        pins=_PAYOUT_EXPORT_PINS,
        triggers={**{(t, f"{t}_append_only{x}"): ("ledger_entries_append_only", "BEFORE", level, events)
                     for t in _EXPORT_TABLES
                     for x, level, events in (("", "ROW", frozenset({"UPDATE", "DELETE"})),
                                              ("_truncate", "STATEMENT", frozenset({"TRUNCATE"})))},
                  **{(t, f"{t}_payout_fence"): ("payout_source_fence", "AFTER", "STATEMENT",
                                                frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE"}))
                     for t in _PAYOUT_FENCED}},
        definers=frozenset({"ledger_payout_export_batch"}),
        fn_acls={"ledger_payout_batch_problem": frozenset(), "ledger_payout_batch_payment_block": frozenset(),
                 "ledger_payout_export_batch": frozenset({"hyperchat_app"}), "ledger_payout_lock": frozenset(),
                 "payout_source_fence": frozenset()},
        relations={t: {"data": False} for t in _EXPORT_TABLES},
        table_acls={"ledger_payout_exports": {"hyperchat_readonly": ("SELECT",)},
                    "ledger_payout_export_deliveries": {"hyperchat_readonly": ("SELECT",),
                                                        "hyperchat_app": ("SELECT",)}},
        runtime_rights={"ledger_payout_exports": frozenset(),
                        "ledger_payout_export_deliveries": frozenset({("hyperchat_app", "SELECT")})},
    ),
    "0098": _delta(
        "A1 core (0098, assigned by the owner 2026-12-14; owner decision A1 2026-12-13): settlement FX at the actual evidenced rate. The "
        "append-only ledger_fx_settlements (0067's ledger_entries_append_only, the owner too; readonly SELECT only; the "
        "verifier reads none of its rows) holds one record per non-INR donation, the settled marker, a zero difference "
        "included; ledger_fx_settle and its walker ledger_fx_settle_pending (SECURITY DEFINER, EXECUTE the owner only) "
        "write the record and, only for a non-zero difference, 0083's fx_settlement_adjustment entry. ledger_fx_unsettled "
        "is re-rendered (same signature and owner-only ACL) over every recognized non-INR donation on both gateways "
        "without a record. No payout figure, share, rule, instruction or batch function is written or replaced.",
        functions={"ledger_fx_settle": _fn("p_donation uuid", "text", "plpgsql", _SPT_ONLY),
                   "ledger_fx_settle_pending": _fn("p_max integer", "jsonb", "plpgsql", _SPT_ONLY)},
        pins={"ledger_fx_settle": "5a5811daf146783f7966761ba5752b87",  # md5(prosrc), PostgreSQL 17
              "ledger_fx_settle_pending": "b1aa101e03369182b4b9aeb6fb205bb9",
              "ledger_fx_unsettled": "ac607d5d79095b0d9b523fe902ee8bda"},  # re-pinned: the A1 re-render (K2)
        triggers={("ledger_fx_settlements", "ledger_fx_settlements_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_fx_settlements", "ledger_fx_settlements_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"ledger_fx_settle", "ledger_fx_settle_pending"}),
        fn_acls={"ledger_fx_settle": frozenset(), "ledger_fx_settle_pending": frozenset(),
                 "ledger_fx_unsettled": frozenset()},  # re-revoked by the re-render: still owner-only
        relations={"ledger_fx_settlements": {"data": False}},
        table_acls={"ledger_fx_settlements": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"ledger_fx_settlements": frozenset()},
    ),
    "0099": _delta(
        "A5 automated settlement synchronization (0099 on 0098; owner decision A5 2026-12-13): READ-ONLY "
        "provider settlements written into 0094's tables as API batches (batches.source widened, an API batch has no "
        "admin and no grant). Three append-only owner-owned tables (sync runs, manual requests, discrepancies), "
        "hyperchat_readonly SELECT only; the new role hyperchat_settle (LOGIN NOINHERIT, no edges, USAGE on schema "
        "public, no table access) with EXECUTE on its five sync definers only; hyperchat_worker the stale check; "
        "hyperchat_app the step-up anchored manual request and two reads; the owner-only alert writer. No bank "
        "receipt, ledger entry, payout rule, instruction or figure is written; no payment, refund, settlement or "
        "transfer is initiated.",
        functions={"ledger_settlement_sync_alert": _fn("p_kind text, p_code text, p_context jsonb", "boolean", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_sync_start": _fn("p_provider text, p_interval_hours integer, p_lookback_days integer, p_overlap_days integer", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_sync_apply": _fn("p_run uuid, p_ref text, p_status text, p_utr text, p_currency text, p_reported bigint, p_rows jsonb", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_sync_report": _fn("p_run uuid, p_ref text, p_code text", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_sync_finish": _fn("p_run uuid, p_ok boolean, p_code text, p_fetched_to timestamp with time zone, p_settlements integer", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_sync_check_stale": _fn("", "integer", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_sync_request": _fn("p_provider text", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_sync_overview": _fn("", "record", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_discrepancies_list": _fn("p_provider text", "record", "sql", _SPT_ONLY, volatile="s")},
        pins={"ledger_settlement_sync_alert": "3da56a7c862c82de4b0204fd4b236bfb",
              "ledger_settlement_sync_start": "53a7c862f309caaff5d6c0b46e66ac43",
              "ledger_settlement_sync_apply": "30558cd66708d61e89ecc616395f46d3",
              "ledger_settlement_sync_report": "a13a9ce966f8fb9bce0ae2d5e80f8c75",
              "ledger_settlement_sync_finish": "412f64a3977737fa227f15f30fa6998a",
              "ledger_settlement_sync_check_stale": "78006105bf49fe0d87e942e72f24180d",
              "ledger_settlement_sync_request": "46f6683349846b3e06e80d67d609f3a2",
              "ledger_settlement_sync_overview": "ecdc075345a1ccddf885e3c45a86496e",
              "ledger_settlement_discrepancies_list": "7c3d8143fc96b12591a0b53c926acca4"},  # md5(prosrc)
        triggers={("ledger_settlement_sync_requests", "ledger_settlement_sync_requests_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_sync_requests", "ledger_settlement_sync_requests_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlement_sync_runs", "ledger_settlement_sync_runs_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_sync_runs", "ledger_settlement_sync_runs_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"})),
                  ("ledger_settlement_discrepancies", "ledger_settlement_discrepancies_append_only"):
                  ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"})),
                  ("ledger_settlement_discrepancies", "ledger_settlement_discrepancies_append_only_truncate"):
                  ("ledger_entries_append_only", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))},
        definers=frozenset({"ledger_settlement_discrepancies_list", "ledger_settlement_sync_alert", "ledger_settlement_sync_apply", "ledger_settlement_sync_check_stale", "ledger_settlement_sync_finish", "ledger_settlement_sync_overview", "ledger_settlement_sync_report", "ledger_settlement_sync_request", "ledger_settlement_sync_start"}),
        fn_acls={"ledger_settlement_sync_alert": frozenset(),
                 "ledger_settlement_sync_start": frozenset({"hyperchat_settle"}),
                 "ledger_settlement_sync_apply": frozenset({"hyperchat_settle"}),
                 "ledger_settlement_sync_report": frozenset({"hyperchat_settle"}),
                 "ledger_settlement_sync_finish": frozenset({"hyperchat_settle"}),
                 "ledger_settlement_sync_check_stale": frozenset({"hyperchat_settle", "hyperchat_worker"}),
                 "ledger_settlement_sync_request": frozenset({"hyperchat_app"}),
                 "ledger_settlement_sync_overview": frozenset({"hyperchat_app"}),
                 "ledger_settlement_discrepancies_list": frozenset({"hyperchat_app"})},
        relations={"ledger_settlement_sync_requests": {"data": False}, "ledger_settlement_sync_runs": {"data": False}, "ledger_settlement_discrepancies": {"data": False}},
        table_acls={"ledger_settlement_sync_requests": {"hyperchat_readonly": ("SELECT",)},
                    "ledger_settlement_sync_runs": {"hyperchat_readonly": ("SELECT",)},
                    "ledger_settlement_discrepancies": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"ledger_settlement_sync_requests": frozenset(),
                        "ledger_settlement_sync_runs": frozenset(),
                        "ledger_settlement_discrepancies": frozenset()},
        roles={"hyperchat_settle": {"login": True, "inherit": False}},
        schema_usage=frozenset({"hyperchat_settle"}),
    ),
    "0100": _delta(
        "two of 0093's read-only admin readers re-rendered (same signatures and ACL, EXECUTE "
        "hyperchat_app only): ledger_admin_summary names the batch close's own exclusion (0097's "
        "text) and 0084's gate per provider, and both readers take 0098's settlement record as the "
        "settled marker; no table, grant, trigger or role changes and no write",
        pins={"ledger_admin_summary": "832f8fdea60f673c7af8a4fbbb29df13"},  # md5(prosrc) of the rendered body
        fn_acls={"ledger_admin_summary": frozenset({"hyperchat_app"})},
    ),
    "0101": _delta(
        "platform reserve records (row 7.8, 0101 on 0100; owner decision A8 C 2026-12-13): RECORDS ONLY. Two append-only "
        "owner-owned tables (0067's ledger_entries_append_only, the owner too; hyperchat_readonly SELECT only; the "
        "verifier reads none of their rows) and three functions only the owner may execute (set the limits, record a "
        "movement, read the position; none is SECURITY DEFINER). The limits ship empty, so every movement is refused. "
        "No payout, creator or agency figure reads them and no existing object is replaced.",
        functions={"ledger_platform_reserve_limits_set": _fn(
                       "p_min_balance_inr_paise bigint, p_max_balance_inr_paise bigint, p_max_movement_inr_paise bigint, "
                       "p_effective_from timestamp with time zone, p_reason text", "bigint", "plpgsql", _SPT_ONLY),
                   "ledger_platform_reserve_record": _fn(
                       "p_kind text, p_amount_inr_paise bigint, p_reason text, p_evidence_ref text, "
                       "p_evidence_sha256 text, p_approval_ref text", "record", "plpgsql", _SPT_ONLY),
                   "ledger_platform_reserve_position": _fn("p_as_of timestamp with time zone", "record", "plpgsql",
                                                           _SPT_ONLY, volatile="s")},
        pins={"ledger_platform_reserve_limits_set": "937ea2679b00142f5c3f81d0cd4fbafe",  # md5(prosrc), PostgreSQL 17
              "ledger_platform_reserve_record": "5cb2a6c2fd85cb789de50065ea160eee",
              "ledger_platform_reserve_position": "63ad862d9bdf8e0d19db2308cb55b303"},
        triggers={(t, f"{t}_append_only{suffix}"): ("ledger_entries_append_only", "BEFORE", level, frozenset(events))
                  for t in _RESERVE_TABLES
                  for suffix, level, events in (("", "ROW", ("UPDATE", "DELETE")), ("_truncate", "STATEMENT", ("TRUNCATE",)))},
        fn_acls={"ledger_platform_reserve_limits_set": frozenset(), "ledger_platform_reserve_record": frozenset(),
                 "ledger_platform_reserve_position": frozenset()},
        relations={t: {"data": False} for t in _RESERVE_TABLES},
        table_acls={t: {"hyperchat_readonly": ("SELECT",)} for t in _RESERVE_TABLES},
        runtime_rights={t: frozenset() for t in _RESERVE_TABLES},
    ),
    "0102": _delta(
        "creator fee hardening (row 7.12, 0102 on 0101; assigned by the owner 2026-12-15): ledger_creator_rate_set is "
        "re-rendered (same signature, definer and hyperchat_app-only ACL) and refuses a change without the acting "
        "administrator's own step-up grant in draft enforcement too, or with a start more than 366 days ahead; "
        "ledger_admin_creator_rates is a new read-only definer (an active admin only, EXECUTE hyperchat_app) over one "
        "creator's rate history. No table, table grant, trigger, role, rate row, ledger entry or rule changes.",
        functions={"ledger_admin_creator_rates": _fn("p_actor uuid, p_streamer uuid, p_limit integer, p_offset integer",
                                                     "record", "plpgsql", _SPT_ONLY, volatile="s")},
        pins={"ledger_creator_rate_set": "4d0503bef56c52b49c6e4bfa7c0ad03a",  # re-pinned; md5(prosrc), PostgreSQL 17
              "ledger_admin_creator_rates": "b9201d5e36aafb4af0e77935223eb936"},
        definers=frozenset({"ledger_admin_creator_rates"}),
        fn_acls={"ledger_admin_creator_rates": frozenset({"hyperchat_app"})},
    ),
    "0103": no_payment_delta("Partner Program international agency support (Partner item 14; fail-closed, no country "
                             "enabled): agency_currency_precision (seeded) and agency_payout_countries (new tables, "
                             "not TRIGGER_RELS; append-only via 0067's ledger_entries_append_only, unchanged), a "
                             "known-currency trigger on agency_invoice_thresholds and agency_invoices, and the "
                             "agency_payout_availability reader. No payment object, role or grant on one changes"),
    "0104": no_payment_delta("Partner Program G7 (fail-closed): agency_payee_verifications becomes a masked, "
                             "append-only verify / revoke event log with its definer; agency_affiliations gains "
                             "'active' (a guard trigger) and its activation definer (0082's case step and verdict); "
                             "agency_invoice_decide (0080's body), agency_payout_availability and 0080's "
                             "agency_affiliation_was_active re-created; two step-up actions. No payment object, role or grant on one changes"),
    "0105": no_payment_delta("Partner Program G2 (fail-closed): agency_finance_switches (owner-only, append-only), a "
                             "funds-control evidence seam returning NULL, and the agency commission eligibility writer "
                             "and its pending walker (EXECUTE hyperchat_ledger_poster on the walker only). Reads the ledger and PAY-15; writes only "
                             "agency_commission_eligibility. No payment object, role or grant on one changes"),
    "0106": no_payment_delta("Partner Program item 12 (fail-closed, records only): agency_invoices gains 'paid' (0077's "
                             "guard re-rendered: approved -> paid only with a live payment record, paid -> approved only "
                             "by a void), agency_invoice_payments and agency_invoice_payment_voids (append-only), a "
                             "derived reference-claim table with its triggers, the record, correct and void definers "
                             "for hyperchat_app, agency_invoice_balance re-created from 0080 "
                             "with paid_minor, and agency_invoices_payable for the poster role. Agency records only: no "
                             "PAY-15 payment object, role or grant on one changes"),
    "0107": _delta(
        "ALERT-1 alert delivery reliability (owner 2026-12-15): the Discord channel carries a delivery fault, never the "
        "alert. system_alert_delivery_status is the one rule for where an alert stands and alert_next_attempt_at the one "
        "time of the next try (both also read by the admin list); system_alert_channel_wait keeps Discord's own wait. "
        "The one-row alert_delivery_state (owner only); system_alert_claim and _delivered replaced (same "
        "signatures and ACL, the claim now plpgsql); a batch claim and its result for NON-critical summaries and the "
        "outage notice (EXECUTE hyperchat_alertdelivery); the owner-only channel result and acknowledgement; counts "
        "for the admin banner (app, readonly). system_alert_rearm and payment_launch_readiness are re-rendered: "
        "readiness ignores only an acknowledged alert and returns how many there are. No payment, evidence, refund or "
        "hold object is written.",
        functions={"system_alert_claim": _fn("p_max integer, p_base_seconds double precision", "jsonb", "plpgsql",
                                             _SPT_ONLY),
                   "system_alert_delivery_status": _fn("p_notified_at timestamp with time zone, p_context jsonb", "text",
                                                       "sql", _SPT_ONLY, volatile="i"),
                   "alert_next_attempt_at": _fn("", "timestamp with time zone", "sql", _SPT_ONLY, volatile="s"),
                   "system_alert_channel_wait": _fn("p_seconds double precision", "void", "sql", _SPT_ONLY),
                   "alert_channel_result": _fn("p_ok boolean, p_reason text", "void", "plpgsql", _SPT_ONLY),
                   "system_alert_claim_batch": _fn("", "jsonb", "plpgsql", _SPT_ONLY),
                   "system_alert_batch_delivered": _fn("p_ids uuid[], p_outcome text, p_reason text", "text", "plpgsql",
                                                       _SPT_ONLY),
                   "system_alert_acknowledge": _fn("p_alert uuid, p_operator text, p_reason text", "uuid", "plpgsql",
                                                   _SPT_ONLY),
                   "alert_delivery_health": _fn("", "jsonb", "sql", _SPT_ONLY, volatile="s")},
        pins={"alert_channel_result": "eb12e8f4556e97b5c8127f83e0bde4f2",  # md5(prosrc), PostgreSQL 17
              "alert_delivery_health": "9f1488bb5f0db792c473663364b66178",
              "alert_next_attempt_at": "62eea038c50cd1b0ff77e3e1b0bd12b3",
              "payment_launch_readiness": "3a82ba51710a7e3f946229ecaf405cb6",
              "system_alert_acknowledge": "27c73dc3c9820eb400af99f4a9b5a14c",
              "system_alert_batch_delivered": "2b736dbc1b1b2afdc222e482da5a2f1e",
              "system_alert_channel_wait": "01b1972307bf8d317428f0521597b97b",
              "system_alert_claim": "ce8cc6054b183c7992b48a85bf6f9b55",
              "system_alert_claim_batch": "444b9e8525332cd4e5773c13fe71ad87",
              "system_alert_delivered": "3f4ccc40bbc69cbee2b9e26c814f7337",
              "system_alert_delivery_status": "0dac4ee63f7b221ac607b0f924bdf15f",
              "system_alert_rearm": "a4d5a79fd83df63e48204ec9c3c1ec03"},
        definers=frozenset({"system_alert_claim_batch", "system_alert_batch_delivered", "alert_delivery_health",
                            "alert_next_attempt_at", "system_alert_channel_wait"}),
        fn_acls={"system_alert_delivery_status": frozenset({"hyperchat_app", "hyperchat_readonly"}),
                 "alert_next_attempt_at": frozenset({"hyperchat_app", "hyperchat_readonly"}),
                 "system_alert_channel_wait": frozenset({"hyperchat_alertdelivery"}),
                 "system_alert_claim": frozenset({"hyperchat_alertdelivery"}),  # as 0054 left them, granted again
                 "system_alert_delivered": frozenset({"hyperchat_alertdelivery"}),
                 "alert_channel_result": frozenset(), "system_alert_acknowledge": frozenset(),
                 "system_alert_claim_batch": frozenset({"hyperchat_alertdelivery"}),
                 "system_alert_batch_delivered": frozenset({"hyperchat_alertdelivery"}),
                 "alert_delivery_health": frozenset({"hyperchat_app", "hyperchat_readonly"})},
        relations={"alert_delivery_state": {"data": False}},
        table_acls={"alert_delivery_state": OWNER_ONLY},
        runtime_rights={"alert_delivery_state": frozenset()},
    ),
    "0108": no_payment_delta("OBS-2 agency classification (owner 2026-12-15): agencies.classification (unset, real or "
                             "test; public statistics only), its append-only history (not TRIGGER_RELS) and the app "
                             "definer agency_classify; the step-up action CHECK widened; no existing definer redrawn, "
                             "no commission, invoice, hold, payout, ledger or payment object changed"),
    "0109": no_payment_delta("GP-07 creator gateway preference: a nullable streamers.preferred_gateway column with a "
                             "CHECK (razorpay | stripe), written by the dashboard settings and read only to rank the "
                             "payment options. No function, trigger, role or grant changes"),
    "0110": no_payment_delta("Q-65 creator classification (owner 2026-12-15): the append-only history (not TRIGGER_RELS) "
                             "whose newest row marks a creator real or test for the public statistics only, and the app "
                             "definer creator_classify; the step-up action CHECK widened; no existing definer redrawn, "
                             "no checkout, fee, commission, payout, ledger or payment object changed"),
    "0111": _delta(
        "payable balance read (gate P-9 item 5, Q-72; reserved by the owner 2026-12-15): hyperchat_readonly gains "
        "EXECUTE on ledger_payout_figures (0075) and the rounding rule it calls, ledger_rule_tds (0067). Both run with "
        "the caller's rights and cannot write. No body, owner, setting, table right, role or other function changes.",
        fn_acls={n: frozenset({"hyperchat_readonly"}) for n in ("ledger_payout_figures", "ledger_rule_tds")},
    ),
    "0112": no_payment_delta("stored transactional emails (Q-74, owner 2026-12-15): email_deliveries and "
                             "email_delivery_state (new tables, not TRIGGER_RELS), the app definers "
                             "email_delivery_collect, _claim, _settle and _request_receipt and the owner's "
                             "email_delivery_restart (not pinned); they read creators, accounts and agency "
                             "applications, and no payment, commission, payout or ledger object"),
    "0113": no_payment_delta("administrators' commission releases (Q-73, owner 2026-12-15): agency_commission_releases "
                             "(new table, not TRIGGER_RELS) and the app definers agency_commission_releasable and "
                             "agency_commission_release (not pinned); they read the accruals and the payout block rows "
                             "and write 0080's lift records, this table and one operator alert per release, no payment, "
                             "payout or ledger object"),
    "0114": _delta(
        "the admin account history (Q-75, Q-80, Q-87, owner 2026-12-15): admin_closed_history reads times, action codes "
        "and administrators of closed payment and ledger tables. It belongs to hyperchat_history (NOLOGIN NOINHERIT), "
        "whose only member is hyperchat_owner (SET only), with SELECT on exactly those columns and no write; "
        "hyperchat_app may execute it. Table grants do not change. Out of scope: admin_account_events, its writer "
        "admin_account_record, and nine actor columns that lose a foreign key to users.",
        functions={"admin_closed_history": _fn(_HISTORY_ARGS, "record", "sql", _SPT_ONLY, volatile="s")},
        pins={"admin_closed_history": "4c1da4039dc2ab5e04a047c320b5ac7c"},  # md5(prosrc)
        definers=frozenset({"admin_closed_history"}),
        fn_acls={"admin_closed_history": frozenset({"hyperchat_app"})},
        table_acls={rel: {"hyperchat_readonly": ("SELECT",)} for rel in _HISTORY_PAYMENT},  # unchanged
        column_acls={rel: frozenset((c, "hyperchat_history", "SELECT") for c in cols)
                     for rel, cols in _HISTORY_PAYMENT.items()},
        roles={"hyperchat_history": {"login": False, "inherit": False}},
        schema_usage=frozenset({"hyperchat_history"}),
        memberships=APPROVED_MEMBERSHIPS,
        owners={"admin_closed_history": "hyperchat_history"},
        holdings=_history_holdings(HISTORY_COLUMNS),
    ),
    "0115": no_payment_delta("a revoked agency session is final (Q-82, owner 2026-12-16): only the body of 0063's "
                             "agency_sessions_guard changes (not pinned, not TRIGGER_RELS); no table, grant or role"),
    "0116": _delta(
        "transcription allowance (owner 2026-12-15, option B and Q-88): append-only request, call and restart records "
        "with their definers (not payment objects). Two bodies of 0054 are replaced, same signatures, ACLs and "
        "triggers: jobs_state_guard also numbers every claim of a job (jobs.claim_no), and job_enqueue creates no "
        "voice_transcription job any more. Every other branch is 0054's; no payment, evidence, refund, hold, ledger or "
        "payout object changes.",
        pins={"jobs_state_guard": "2fc62407682d3038b54f4a9129bad6ca",  # md5(prosrc)
              "job_enqueue": "f8e6f89cfef7e70818d9eccc3af874a2"},
    ),
    "0117": no_payment_delta("the recorded administrator is the passkey holder (row 20.5, Q-22): stepup_actor_records "
                             "(append-only, SELECT for readonly, no runtime write), stepup_actor_guard (definer, no "
                             "EXECUTE) and its triggers on application, invitation, KYC and agency tables; no payment "
                             "object, role or grant on one changes"),
    "0118": no_payment_delta("creator sign-in data only through hyperchat_auth (row 20.7, Q-16): narrower rights on the "
                             "six sign-in tables, streamers_owner_guard (invoker, no EXECUTE) on streamers (not a "
                             "TRIGGER_REL), hyperchat_auth's grants for the owner transfer, the application invitation "
                             "and the import ledger, two definer functions that purge expired links; "
                             "no payment object, role or grant on one changes"),
    "0119": no_payment_delta("Partner Program 11.14 (agency profile and contacts): agency_profiles and "
                            "agency_profile_events (append-only; SELECT for app and readonly, no runtime write), the "
                            "profile and logo definers for hyperchat_app, and a seeding trigger on agency_applications. "
                            "Agency records only: no PAY-15 payment object, role or grant on one changes"),
    "0120": no_payment_delta("Partner Program 11.16 (termination requests): agency_termination_requests (SELECT for "
                            "app and readonly, no runtime write; a guard trigger lets a row move once from open), the "
                            "create, withdraw and decide definers for hyperchat_app, and a trigger on agency_affiliations "
                            "that closes an open request when the partnership ends. Approval calls 0070's termination "
                            "definer. Agency records only: no PAY-15 payment object, role or grant on one changes"),
    "0121": no_payment_delta("a creator can see their own OBS link again (Q-42): obs_tokens gains a sealed copy and the "
                             "database it was made in, obs_link_reveals (append-only) records who was shown one, "
                             "obs_link_restore_checks which database's links were verified, and a trigger on "
                             "streamers ends every link on an owner change. No PAY-15 payment "
                             "object, role or grant on one changes"),
    "0122": _delta(
        "final exchange rate for both shares (Q-10, Q-133 to Q-135; reserved by the owner 2026-12-20): three append-only "
        "owner-owned tables (0067's ledger_entries_append_only; hyperchat_readonly SELECT on the two records, nobody on "
        "the switch; the verifier reads none of their rows) and definers only the owner may execute, except the gated "
        "walker (EXECUTE hyperchat_ledger_poster only: {\"disabled\": 0} until the owner's switch is on). They add "
        "fx_final_share entries that move the creator's, the platform's and an accrued commission's INR to 0098's "
        "evidenced rate, and HyperChat's own fx_refund_difference. Both posters reverse later refunds at that rate; the "
        "seam and the commission poster (now capped by the recorded ceiling) read it; the payout figures withhold the "
        "foreign donation that is not final; payout_blocks_in_force holds the whole account while a foreign donation is "
        "not reconciled, and the batch close excludes a creator for that instead of for any foreign donation. An INR donation "
        "paid through Stripe counts as foreign in all of it (Q-115; 0098's settle and list too). The shadow build "
        "alerts for PAY-15 holds only. 0097's "
        "payout fence joins the ten tables they read. Same signatures, owners and ACLs. Settlement evidence counts only "
        "when it is complete and consistent (Q-115): five owner-only rules (no definers; the one that says whether a bank "
        "receipt is verified answers no for every receipt), read by 0094's ready, rematch, "
        "receipt record and preview and by 0098's settle and walker, whose bodies are replaced, as is 0099's sync apply; the switch row carries the owner's "
        "limit for the rate. The three administrator reads replaced here ask admin_session_present, which nobody may "
        "run and which is VOLATILE so that a STABLE read sees the sessions as they are now.",
        functions={"admin_session_present": _fn("p_actor uuid", "boolean", "plpgsql", _SPT_ONLY),
                   "ledger_fx_shares_settle": _fn("p_donation uuid", "text", "plpgsql", _SPT_ONLY),
                   "ledger_fx_shares_settle_pending": _fn("p_max integer", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_fx_refund_settle": _fn("p_donation uuid", "text", "plpgsql", _SPT_ONLY),
                   "ledger_fx_evidence_state": _fn("p_donation uuid", "text", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_fx_account_holds": _fn("p_streamer uuid", "record", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_set_fx_shares": _fn("p_on boolean, p_max_rate_change_bp integer, p_operator text, "
                                               "p_approval_reference text, p_reason text", "boolean", "plpgsql",
                                               _SPT_ONLY),
                   "ledger_settlement_confirmed": _fn("p_settlement bigint", "boolean", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_settlement_receipt_verified": _fn("p_receipt bigint", "boolean", "sql", _SPT_ONLY,
                                                             volatile="s"),
                   "ledger_fx_settlement_usable": _fn("p_settlement bigint", "boolean", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_fx_line_usable": _fn("p_line bigint", "boolean", "sql", _SPT_ONLY, volatile="s"),
                   "ledger_fx_rate_state": _fn("p_expected bigint, p_actual bigint", "text", "sql", _SPT_ONLY,
                                               volatile="s"),
                   "ledger_fx_shares_pending_gated": _fn("p_max integer", "jsonb", "plpgsql", _SPT_ONLY)},
        pins={"admin_session_present": "71d25a9f4dce00ae1156e194ba974c49",
              "ledger_fx_shares_settle": "7e659a02b6c1395892da0583066216be",  # md5(prosrc), PostgreSQL 17
              "ledger_fx_shares_settle_pending": "7178f2259dee8bc6f97c53250c8cab84",
              "ledger_fx_refund_settle": "b4d380f4888326e5d830e8c5e4fdcb04",
              "ledger_fx_evidence_state": "435538b1d297c8dbbbe52a00c206fa2f",
              "ledger_fx_account_holds": "24bc3f5b2eb69c7308a8b2e63c0142a3",
              "ledger_set_fx_shares": "ff544a386ddc6f8c8783e339572ac608",
              "ledger_fx_shares_pending_gated": "de0ad97622fb9ae39d739bdbd27a4aab",
              "ledger_settlement_confirmed": "558d3f5a55f6969b3ead5dc7be49ee7e",
              "ledger_settlement_receipt_verified": "ad050583cbed71a40ce7b7aab54337d0",
              "ledger_fx_settlement_usable": "7ede29b94f5931f3f61c269af209bfe9",
              "ledger_fx_line_usable": "0385e6a24170ee53d4ffe95a873f2050",
              "ledger_fx_rate_state": "b186784c714dfa14943bdcd6511e7f09",
              "ledger_post_donation": "46e58a110844d70cda54e1fd2bdb282a",  # from here on: replaced bodies
              "ledger_post_stripe_donation": "46764557ca71d2bc326652aad4ca4b63",
              "ledger_reversal_state": "e5553f2cdaa62f0d0eba9188670fb91b",
              "agency_commission_post": "6a43b3ee5bb6c6ec47a3a1b0316c02d8",
              "ledger_payout_figures": "82cbe2ad1ded506c31c112e54f903e7e",
              "ledger_payout_shadow_build": "c7db2286529273283f3546c158e7d406",
              "ledger_fx_settle": "680d94874e62ac9edb233afb78f81a28",
              "ledger_fx_unsettled": "f7faf11fda24ce64452493daf2f6fb39",
              "payout_blocks_in_force": "bc2f19fef1a4bc62510320f33201ccc5",
              "ledger_payout_batch_close": "bc9be829744512186617b8b609d164f2",
              "ledger_fx_settle_pending": "781cfacfde515fce2cb59cbee20af41b",
              "ledger_settlement_ready": "1a97917abecfe782f260adb3aed75bfd",
              "ledger_settlement_rematch": "900cd4405ce65c2cb38dae231d9da08a",
              "ledger_settlement_receipt_record": "f159658258acb3e5fcee08a85c299422",
              "ledger_settlement_sync_apply": "e998315733546cf88eab2dac8c15a636",
              "ledger_settlement_preview": "be36c04536873fd48b9544e7229c3e81",
              "ledger_admin_summary": "49bdfd88b808bb807b606ba29babc2f3",
              "ledger_admin_entries": "a6bce77b25c170f8c8573d9d55307c24"},
        triggers={**{(t, f"{t}_{suffix}"): spec
                     for t in ("ledger_fx_share_settlements", "ledger_fx_refund_settlements", "ledger_fx_shares_switch")
                     for suffix, spec in (
                         ("append_only", ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))),
                         ("append_only_truncate", ("ledger_entries_append_only", "BEFORE", "STATEMENT",
                                                   frozenset({"TRUNCATE"}))))},
                  **{(t, f"{t}_payout_fence"): ("payout_source_fence", "AFTER", "STATEMENT",
                                                frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE"}))
                     for t in ("ledger_fx_share_settlements", "ledger_fx_settlements", "ledger_settlement_lines",
                               "ledger_settlement_matches", "ledger_settlement_batches", "ledger_settlements",
                               "ledger_settlement_states", "ledger_settlement_line_states",
                               "ledger_settlement_discrepancies", "ledger_settlement_receipts")}},
        definers=frozenset({"admin_session_present", "ledger_fx_shares_settle", "ledger_fx_shares_settle_pending",
                            "ledger_fx_refund_settle",
                            "ledger_fx_evidence_state", "ledger_fx_account_holds", "ledger_set_fx_shares",
                            "ledger_fx_shares_pending_gated"}),
        fn_acls={"admin_session_present": frozenset(), "ledger_fx_shares_settle": frozenset(), "ledger_fx_shares_settle_pending": frozenset(),
                 "ledger_fx_refund_settle": frozenset(), "ledger_fx_evidence_state": frozenset(),
                 "ledger_fx_account_holds": frozenset(), "ledger_set_fx_shares": frozenset(),
                 "ledger_settlement_confirmed": frozenset(), "ledger_settlement_receipt_verified": frozenset(),
                 "ledger_fx_settlement_usable": frozenset(),
                 "ledger_fx_line_usable": frozenset(), "ledger_fx_rate_state": frozenset(),
                 "ledger_fx_shares_pending_gated": frozenset({"hyperchat_ledger_poster"})},
        relations={"ledger_fx_share_settlements": {"data": False}, "ledger_fx_refund_settlements": {"data": False},
                   "ledger_fx_shares_switch": {"data": False}},
        table_acls={"ledger_fx_share_settlements": {"hyperchat_readonly": ("SELECT",)},
                    "ledger_fx_refund_settlements": {"hyperchat_readonly": ("SELECT",)},
                    "ledger_fx_shares_switch": OWNER_ONLY},
        runtime_rights={"ledger_fx_share_settlements": frozenset(), "ledger_fx_refund_settlements": frozenset(),
                        "ledger_fx_shares_switch": frozenset()},
    ),
    "0123": _delta(
        "held funds of rejected donations (Q-25, Q-132; reserved by the owner 2026-12-20): three append-only owner-owned "
        "tables (0067's ledger_entries_append_only; hyperchat_readonly SELECT on the moves and on what a payout "
        "instruction included, nobody on the switch; the verifier reads none of their rows). The payout figures withhold "
        "every donation that is not approved, by status and without a switch, through two new caller's-rights functions "
        "hyperchat_readonly may execute with them; the shadow build records what it includes. ledger_held_sync (owner "
        "only) moves a rejected donation's shares to the held account and back by added held_move entries; the poster's "
        "gated walker over it is off until the owner's switch. The final-share settlement, the account hold and the "
        "commission poster are replaced to leave held money and unapproved donations out; the administrators' entry list knows "
        "the new kind and keeps 0122's session check. No function releases held "
        "money. 0097's payout fence joins three tables. Same signatures, owners and ACLs of every replaced function. Two "
        "owner-only lists name the safeguards creator payouts and agency payments still need; a trigger before INSERT on "
        "seven tables refuses the row while its list is not empty. ledger_payout_batch_problem also asks whether every "
        "donation a batch includes is payable now. Every trigger of three agency payment tables (0105, 0106) is compared "
        "from this head on, with 0106's three trigger functions.",
        functions={"ledger_payout_exported": _fn("p_donation uuid, p_as_of timestamp with time zone", "boolean", "sql",
                                             _SPT_ONLY, volatile="s"),
                   "ledger_payout_donations": _fn("p_streamer uuid, p_as_of timestamp with time zone", "record", "sql",
                                                  _SPT_ONLY, volatile="s"),
                   "ledger_held_sync": _fn("p_donation uuid", "text", "plpgsql", _SPT_ONLY),
                   "ledger_set_held_funds": _fn("p_on boolean, p_operator text, p_approval_reference text, "
                                                "p_reason text", "boolean", "plpgsql", _SPT_ONLY),
                   "ledger_held_pending_gated": _fn("p_max integer", "jsonb", "plpgsql", _SPT_ONLY),
                   "payout_safeguards_missing": _fn("", "text[]", "sql", _SPT_ONLY, volatile="s"),
                   "agency_payment_safeguards_missing": _fn("", "text[]", "sql", _SPT_ONLY, volatile="s"),
                   "payout_safeguard_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
                   "agency_payment_safeguard_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY)},
        adopted={n: {"expect": _fn("", "trigger", "plpgsql", _SPT), "pin": pin, "acl": frozenset()} for n, pin in (
            ("agency_invoice_payment_correction_guard", "1667810fa297c93d2fe23f8ca208a672"),
            ("agency_invoice_payment_reference_claim", "cd4e0706e46b1c664a2166d2f6072004"),
            ("agency_invoice_payment_reference_release", "cea6b44d44353d89a7987e868245e2d0"))},
        pins={"ledger_payout_exported": "6d5c303aa50675fac5561f27907843b7",  # md5(prosrc), PostgreSQL 17
              "ledger_payout_donations": "4077ff9673f7212daa80074ec74ed129",
              "ledger_held_sync": "5549c106e93cfb716cdccc7471ed2785",
              "ledger_set_held_funds": "f668633f6a13b0028d7f06b35da54cb9",
              "ledger_held_pending_gated": "eda67229b88d59bf56545e7c4bffe9b4",
              "payout_safeguards_missing": "3ec3696ae9f5fcdfe85d23337fd578de",
              "agency_payment_safeguards_missing": "18d3311ef8e6e6d0c65702e81f35135c",
              "payout_safeguard_guard": "1f8c2c924f7ea38e9107dda3b978cd7d",
              "agency_payment_safeguard_guard": "f2bc0d87f17c6b85f0548d7fc055deb5",
              "ledger_payout_figures": "5b0ab3e6395877a6f1220136d83752ac",  # from here on: replaced bodies
              "ledger_payout_shadow_build": "f7d335327104159e1311481c9fa125e3",
              "ledger_payout_batch_problem": "1280e9fb8e2e3f9c621c1af7f2f4acf2",
              "ledger_fx_shares_settle": "ba9f0d98edd55734d3e00ead7700e2d9",
              "ledger_fx_account_holds": "77b6ad5635a5b2dd383a530b24b59962",
              "agency_commission_post": "f2aa601bbaf903b362a9cf47f34ca95a",
              "ledger_admin_entries": "580199c0981e5fef88769a84da63a334"},
        triggers={**{(t, f"{t}_{suffix}"): spec
                     for t in ("ledger_held_moves", "ledger_payout_instruction_donations", "ledger_held_funds_switch",
                               "agency_finance_switches", "agency_invoice_payments", "agency_invoice_payment_voids")
                     for suffix, spec in (
                         ("append_only", ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))),
                         ("append_only_truncate", ("ledger_entries_append_only", "BEFORE", "STATEMENT",
                                                   frozenset({"TRUNCATE"}))))},
                  ("agency_invoice_payments", "agency_invoice_payments_correction"):
                  ("agency_invoice_payment_correction_guard", "BEFORE", "ROW", frozenset({"INSERT"})),
                  ("agency_invoice_payments", "agency_invoice_payments_claim"):
                  ("agency_invoice_payment_reference_claim", "AFTER", "ROW", frozenset({"INSERT"})),
                  ("agency_invoice_payment_voids", "agency_invoice_payment_voids_release"):
                  ("agency_invoice_payment_reference_release", "AFTER", "ROW", frozenset({"INSERT"})),
                  **{(t, f"{t}_payout_fence"): ("payout_source_fence", "AFTER", "STATEMENT",
                                                frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE"}))
                     for t in ("ledger_payout_instruction_donations", "ledger_payout_batch_lines",
                               "ledger_payout_batch_events")},
                  **{(t, f"{t}_safeguard"): (guard, "BEFORE", "ROW", frozenset({"INSERT"}))
                     for guard, tables in (
                         ("payout_safeguard_guard", ("ledger_payout_approval_policy", "ledger_payout_manifests",
                                                     "ledger_payout_exports", "ledger_payout_export_deliveries",
                                                     "payment_payout_clearances")),
                         ("agency_payment_safeguard_guard", ("agency_finance_switches", "agency_invoice_payments")))
                     for t in tables}},
        definers=frozenset({"ledger_held_sync", "ledger_set_held_funds", "ledger_held_pending_gated",
                            "agency_invoice_payment_correction_guard", "agency_invoice_payment_reference_claim",
                            "agency_invoice_payment_reference_release"}),
        fn_acls={"ledger_payout_exported": frozenset({"hyperchat_readonly"}),
                 "ledger_payout_donations": frozenset({"hyperchat_readonly"}),
                 "ledger_held_sync": frozenset(), "ledger_set_held_funds": frozenset(),
                 "ledger_held_pending_gated": frozenset({"hyperchat_ledger_poster"}),
                 "payout_safeguards_missing": frozenset(), "agency_payment_safeguards_missing": frozenset(),
                 "payout_safeguard_guard": frozenset(), "agency_payment_safeguard_guard": frozenset()},
        relations={"ledger_held_moves": {"data": False}, "ledger_payout_instruction_donations": {"data": False},
                   "ledger_held_funds_switch": {"data": False}},
        table_acls={"ledger_held_moves": {"hyperchat_readonly": ("SELECT",)},
                    "ledger_payout_instruction_donations": {"hyperchat_readonly": ("SELECT",)},
                    "ledger_held_funds_switch": OWNER_ONLY},
        runtime_rights={"ledger_held_moves": frozenset(), "ledger_payout_instruction_donations": frozenset(),
                        "ledger_held_funds_switch": frozenset()},
    ),
    "0124": _delta(
        "settlement evidence is the recorded owner's, with a passkey (item 8.5, Q-11, owner 2026-12-16): shadow "
        "evidence only, no ledger entry, payout figure or payment object changes. ledger_settlement_receipt_record is "
        "now a hyperchat_app definer with a documents argument; it and the file import take the recorded owner's "
        "step-up grant through ledger_settlement_owner_grant (owner-only), which holds the grant's own live session until "
        "the transaction ends and needs READ COMMITTED. The record of an international transfer "
        "(gate P-14) is closed: ledger_settlement_transfers has a CHECK (false) and every other transfer table needs a "
        "row of it; the app gets its preview, record and list. The six new tables are append-only and owner-owned "
        "(hyperchat_readonly SELECT; the verifier reads none of their rows). ledger_settlement_owner_guard refuses a "
        "file batch, receipt, transfer or document without that grant, the database owner's too. "
        "ledger_settlement_reconcile, the sync and every FX function are unchanged.",
        functions={"ledger_settlement_receipt_record": _fn(
                       "p_provider text, p_stage text, p_settlement_ref text, p_reference text, p_currency text, "
                       "p_amount bigint, p_received_on date, p_last4 text, p_note text, p_supersedes bigint, "
                       "p_documents jsonb", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_owner_grant": _fn(
                       "p_action text, p_target text, p_params jsonb, p_anchor text, OUT o_result text, "
                       "OUT o_grant uuid, OUT o_actor uuid", "record", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_owner_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_transfer_check": _fn("p jsonb", "text", "plpgsql", _SPT_ONLY, "s"),
                   "ledger_settlement_transfer_preview": _fn("p_actor uuid, p_transfer jsonb", "jsonb", "plpgsql",
                                                             _SPT_ONLY, "s"),
                   "ledger_settlement_transfer_record": _fn("p_transfer jsonb", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_settlement_transfers_list": _fn("", "record", "sql", _SPT_ONLY, "s")},
        pins={"ledger_settlement_import": "0c8f04fd7476b38cf9ca3a938a003f22",  # md5(prosrc)
              "ledger_settlement_preview": "29d695bfe0abe02ba947d2d5cb730927",
              "ledger_settlement_receipt_record": "3ab6f0c366d319cd5d4c1ee718e49039",
              "ledger_settlement_receipts_list": "1821b8864e594e8f1fe144777f8d3337",
              "ledger_settlement_owner_grant": "de35111d773580188bc6e66d3fc6abd2",
              "ledger_settlement_owner_guard": "c315e197975c24dbcabdd6f7df51227d",
              "ledger_settlement_transfer_check": "267d8c99e3a01ebfc1d05404e95f28f5",
              "ledger_settlement_transfer_preview": "9f70ce9538c216f4e20dd0e89a4fa42c",
              "ledger_settlement_transfer_record": "846f35b38672502d905e65af4aae5f86",
              "ledger_settlement_transfers_list": "21445f5c93db25a92d9cb0ac7a2383ed"},
        triggers={**{(t, f"{t}_{suffix}"): spec for t in _OWNER_RECORD_TABLES for suffix, spec in (
                      ("append_only", ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))),
                      ("append_only_truncate", ("ledger_entries_append_only", "BEFORE", "STATEMENT",
                                                frozenset({"TRUNCATE"}))))},
                  **{(t, f"{t}_owner_guard"): ("ledger_settlement_owner_guard", "BEFORE", "ROW", frozenset({"INSERT"}))
                     for t in ("ledger_settlement_batches", "ledger_settlement_receipts", *_OWNER_RECORD_TABLES)}},
        definers=frozenset({"ledger_settlement_receipt_record", "ledger_settlement_transfer_preview",
                            "ledger_settlement_transfer_record", "ledger_settlement_transfers_list"}),
        fn_acls={"ledger_settlement_receipt_record": frozenset({"hyperchat_app"}),
                 "ledger_settlement_receipts_list": frozenset({"hyperchat_app"}),  # recreated, same grant
                 "ledger_settlement_transfer_preview": frozenset({"hyperchat_app"}),
                 "ledger_settlement_transfer_record": frozenset({"hyperchat_app"}),
                 "ledger_settlement_transfers_list": frozenset({"hyperchat_app"}),
                 "ledger_settlement_owner_grant": frozenset(), "ledger_settlement_owner_guard": frozenset(),
                 "ledger_settlement_transfer_check": frozenset()},
        relations={t: {"data": False} for t in _OWNER_RECORD_TABLES},
        table_acls={t: {"hyperchat_readonly": ("SELECT",)} for t in _OWNER_RECORD_TABLES},
        runtime_rights={t: frozenset() for t in _OWNER_RECORD_TABLES},
    ),
    "0133": _delta("the passkey for an agency's payee verification covers exactly the row recorded and is needed in every "
                   "enforcement state: the body of 0104's agency_verification_record changes (not compared here). 0123's list "
                   "of the safeguards agency payments still need leaves out payee_verification_bound only while that text and "
                   "0117's trigger are installed and every verification that counts was approved for its row; the other four "
                   "entries stay. No other PAY-15 payment object, role or grant changes",
                   pins={"agency_payment_safeguards_missing": "602752dca34b5e126c6aed1488218036"}),
    "0134": _delta(
        "passkeys for confirming a refund and resolving a captured payment (Q-111, SR-C1-8): payment_refund_confirm loses "
        "its administrator argument and takes the administrator from the step-up grant; the new payment_capture_resolve "
        "(EXECUTE app only) is the one writer of a resolution, and system_alert_record no longer accepts that kind; "
        "payment_refund_confirmations keeps the grant, the payment_refund_queue view shows the account.",
        functions={"payment_refund_confirm": _fn("p_payment_id text, p_reason text, p_reference text", "record", "plpgsql",
                                                 _SPT_ONLY),
                   "payment_capture_resolve": _fn("p_payment_id text, p_resolution text, p_refund_id text", "record",
                                                  "plpgsql", _SPT_ONLY)},
        pins={"payment_refund_confirm": "ce71e7fce00b9ad64cb4b62940f23e9d",
              "payment_capture_resolve": "1b6afdc8b80970b19658439caff43d27",
              "system_alert_record": "e6d2a8051529b006d341415b202e934c"},
        definers=frozenset({"payment_refund_confirm", "payment_capture_resolve"}),
        fn_acls={"payment_refund_confirm": frozenset({"hyperchat_app"}),
                 "payment_capture_resolve": frozenset({"hyperchat_app"})},
    ),
    "0135": _delta(
        "audit records only as the API's own transaction made them: narrower writes for "
        "hyperchat_app, hyperchat_auth and hyperchat_worker on application_events, creator_status_events, "
        "streamer_name_changes, streamers (DELETE) and users (id), their guards, stepup_actor_records.xact, and four "
        "administrator columns without a foreign key. admin_session_hold, which no runtime role may run, is pinned: "
        "every check of a signed-in administrator before a write goes through it. No PAY-15 payment object, role or "
        "grant on one changes.",
        functions={"admin_session_hold": _fn("p_actor uuid", "boolean", "plpgsql", _SPT_ONLY)},
        pins={"admin_session_hold": "b42cc529771a013093710d1621e9e082"},  # md5(prosrc) of the rendered body
        definers=frozenset({"admin_session_hold"}),
        fn_acls={"admin_session_hold": frozenset()},
    ),
    "0136": no_payment_delta("a passkey for rejecting a creator's or an agency's application and for an administrator's "
                             "rename, a creator's name only with its record, and which records a passkey "
                             "proves. No PAY-15 payment object, role or grant on one changes"),
    "0137": _delta(
        "every function that takes an administrator's name asks for one who is signed in (0137, owner 2026-12-23): 24 "
        "bodies change by that question, asked again before a write (admin_session_hold, 0135), and by their refusal of a "
        "stricter isolation level (same signatures, definers and ACLs), two of them pinned here: "
        "ledger_creator_rate_set and ledger_admin_creator_rates (0102's). 0122 has the check of the ledger's entry list, "
        "summary and settlement preview. A trigger asks the same of an invitation (user_invites is not in TRIGGER_RELS). "
        "agency_payment_safeguards_missing expects the new text of agency_verification_record, one of the 24. "
        "No table, table grant, role, rate row, ledger entry or rule changes.",
        pins={"agency_payment_safeguards_missing": "8b71340b0b1b9d028e6695aa4bb5bb18",
              "ledger_creator_rate_set": "9967ba7b80cfb48426d1884ea9ee2a49",  # re-pinned; md5(prosrc) of the rendered bodies
              "ledger_admin_creator_rates": "418742c24baf988c54c3525c8fe7eea3"},
    ),
    "0138": _delta(
        "agency invoices and their hand-made payment records (0138, SR-A2-1, SR-A2-4): four functions re-rendered with "
        "the same signatures and grants, none a PAY-15 payment object. agency_payment_safeguards_missing leaves out "
        "voided_payment_kept while those four texts and three triggers are in place. No role or grant changes.",
        pins={"agency_payment_safeguards_missing": "6a65f6cd344a58ccae7cdb41fe77756f"}),
    "0139": _delta(
        "six existing functions that decide whether an approval, its passkey or its session is valid are pinned as they "
        "are (0139, owner 2026-12-23), because 0140 changes them. The migration only restates the rights they have: no "
        "body, owner, setting, right, table or row changes.",
        adopted={
            "stepup_consume": {
                "expect": _fn("p_grant uuid, p_user uuid, p_session uuid, p_action text, p_target text, "
                              "p_params_hash text", "text", "plpgsql", _SPT),
                "pin": "416c9b810bcd3d84366ab78aaa6fb674",
                "acl": frozenset({"hyperchat_app", "hyperchat_auth", "hyperchat_lifecycle"})},
            "stepup_session_aal": {
                "expect": _fn("p_session uuid", "smallint", "sql", _SPT, volatile="s"),
                "pin": "11266f3ea4b5b1a43be1138044b17ef7",
                "acl": frozenset({"hyperchat_stepup", "hyperchat_app", "hyperchat_auth", "hyperchat_lifecycle"})},
            "stepup_guard_challenges": {"expect": _fn("", "trigger", "plpgsql", _SP),
                                        "pin": "32f499f3c5f1b622676e6d1fa05bb5e1", "acl": frozenset()},
            "stepup_approve_credential": {
                "expect": _fn("p_email text, p_fingerprint text, p_operator text, p_verified_by text", "text", "plpgsql",
                              _SP),
                "pin": "0a138f5a8a82456bfd321d905e3f3616", "acl": frozenset()},
            "admin_account_record": {
                "expect": _fn("p_action text, p_user uuid, p_session uuid, p_subject uuid, p_related uuid, "
                              "p_fields text[], p_old_role text, p_new_role text, p_old_active boolean, "
                              "p_new_active boolean, p_sessions integer", "uuid", "plpgsql", _SPT_ONLY),
                "pin": "a3c7c024010f759c20cad06585635d72",
                "acl": frozenset({"hyperchat_app", "hyperchat_auth"})},
            "auth_guard_sessions": {"expect": _fn("", "trigger", "plpgsql", _SP),
                                    "pin": "a2ad2afe7a8afcff674a9a2511d5af1c", "acl": frozenset()}},
        definers=frozenset({"stepup_consume", "stepup_session_aal", "admin_account_record"}),
    ),
    "0140": _delta(
        "an approval, its passkey and its session stay valid until the protected action is finished (0140, owner "
        "2026-12-23). The six functions of 0139 are re-pinned (same signatures, definers and ACLs): stepup_consume and "
        "admin_account_record hold what they checked and need READ COMMITTED, these and three more compare an expiry with "
        "the real clock, stepup_approve_credential locks the account first. Three functions outside I10's scope (creator "
        "status, restriction, onboarding invitation) also lock the account first. No payment object, table, right, amount "
        "or accounting time changes.",
        pins={"stepup_consume": "252a909616746aaec5879f37c3920f5c",
              "stepup_session_aal": "f5cc2c8b560ee0c587d40af1c8bd9d3f",
              "stepup_guard_challenges": "d9d2b777e34f608654fe75e536604466",
              "stepup_approve_credential": "c755446d8f2122f38d8fa9b6faab431f",
              "admin_account_record": "939768d2ef95e45ecaad8524939477ea",
              "auth_guard_sessions": "1bfbf3524817fb930e8d49a3a8b97907"},
    ),
    "0150": _delta(
        "creator reserves, adjustments with the recorded owner's passkey, and one confirmation after a restore (owner "
        "2026-12-25, draft). Five append-only owner-owned tables (hyperchat_readonly SELECT; the verifier reads none of "
        "their rows). ledger_shadow_adjustment_record is now a hyperchat_app definer that takes the recorded owner's "
        "step-up grant instead of an administrator's id; ledger_creator_reserve_record and "
        "ledger_payout_restore_confirm take the same grant, and ledger_adjustments_guard refuses a row of the three "
        "tables without it. The payout figures add up ledger_payout_shares, which gives per donation and adjustment what is settled and "
        "held; every calculation stores them, records which rejection uncovered which debt (a note, no money), and stops a "
        "creator whose records do not explain what is owed; a write-off that was too high stops one until the recorded owner has "
        "decided on it with a passkey (a deduction that names it, or an amount left, which moves no money). An exported payout "
        "counts for good. The batch check refuses, and "
        "the batch close leaves out, a creator whose newest reserve step is another one than the instruction's. A trigger "
        "on the payout batches, voids, events, manifests, exports, deliveries, clearances, shares, marks and notes refuses a row until the recorded "
        "owner has confirmed the reserves, adjustments, exports and voided exported lines of this database; until then the "
        "walk's first step expires and voids nothing, no payout is calculated and its last one closes no batch. 0097's payout fence joins the reserve "
        "steps and "
        "payment_recovery_events. A payout step reads the gate and the payment blocks once for all its creators (payout_blocks_of, "
        "owner only). admin_closed_history also reads who recorded the three kinds of row and when. "
        "payment_payout_block_rows and payment_evidence_fp read the current evidence once a call instead of once per paid "
        "donation; their results are unchanged.",
        functions={"ledger_shadow_adjustment_record": _fn(
                       "p_streamer uuid, p_kind text, p_amount_inr_paise bigint, p_reason text, p_evidence_ref text, "
                       "p_evidence_sha256 text, p_follows bigint, p_undoes bigint, p_recorded_at timestamp with time zone, "
                       "p_covers text, p_resolves bigint", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_creator_reserve_record": _fn(
                       "p_streamer uuid, p_kind text, p_step text, p_previous bigint, p_amount_inr_paise bigint, "
                       "p_rate_bp integer, p_reason text, p_creator_text text, p_release_condition text, p_review_on date, "
                       "p_evidence_ref text, p_evidence_sha256 text, p_recorded_at timestamp with time zone", "jsonb", "plpgsql",
                       _SPT_ONLY),
                   "ledger_payout_restore_confirm": _fn(
                       "p_database text, p_fingerprint text, p_reserve_steps bigint, p_adjustments bigint, "
                       "p_exports bigint, p_exported_voids bigint, p_reason text, p_evidence_ref text, "
                       "p_evidence_sha256 text", "jsonb", "plpgsql", _SPT_ONLY),
                   "ledger_creator_reserves_list": _fn(
                       "p_actor uuid, p_streamer uuid, p_limit integer, p_offset integer", "record", "plpgsql", _SPT_ONLY,
                       "s"),
                   "ledger_creator_adjustments_list": _fn(
                       "p_actor uuid, p_streamer uuid, p_limit integer, p_offset integer", "record", "plpgsql", _SPT_ONLY,
                       "s"),
                   "ledger_payout_restore_state": _fn("p_actor uuid", "record", "plpgsql", _SPT_ONLY, "s"),
                   "ledger_creator_reserve_own": _fn("p_streamer uuid", "jsonb", "sql", _SPT_ONLY, "s"),
                   "ledger_donation_arrived": _fn("p_donation uuid", "timestamp with time zone", "sql", _SPT_ONLY, "s"),
                   "ledger_creator_reserve_steps": _fn("p_streamer uuid", "jsonb", "sql", _SPT_ONLY, "s"),
                   "ledger_owner_records_state": _fn(
                       "OUT o_intact boolean, OUT o_reserve_steps bigint, OUT o_adjustments bigint, OUT o_exports bigint, "
                       "OUT o_exported_voids bigint, OUT o_fingerprint text",
                       "record", "sql", _SPT_ONLY, "s"),
                   "ledger_payout_restore_confirmed": _fn("", "boolean", "sql", _SPT_ONLY, "s"),
                   "ledger_payout_restore_guard": _fn("", "trigger", "plpgsql", _SPT_ONLY),
                   "ledger_creator_exported_batches": _fn("p_streamer uuid, p_until timestamp with time zone", "jsonb",
                                                          "sql", _SPT_ONLY, "s"),
                   "ledger_payout_shares": _fn(
                       "p_streamer uuid, p_as_of timestamp with time zone, p_without bigint, p_amount bigint", "record", "sql",
                       _SPT_ONLY, "s"),
                   "ledger_creator_facts": _fn("p_streamer uuid", "record", "sql", _SPT_ONLY, "s"),
                   "ledger_standing_rejections": _fn("p_streamer uuid", "uuid[]", "sql", _SPT_ONLY, "s"),
                   "ledger_not_counting": _fn("p_streamer uuid, p_at timestamp with time zone", "uuid[]", "sql", _SPT_ONLY,
                                              "s"),
                   "ledger_creator_debts": _fn(
                       "p_streamer uuid, p_at timestamp with time zone, p_gone uuid[], p_skip bigint, p_marked boolean, "
                       "p_today boolean", "record", "sql", _SPT_ONLY, "s"),
                   "ledger_reinstatements_due": _fn("p_streamer uuid", "record", "sql", _SPT_ONLY, "s"),
                   "ledger_reinstatements_missing": _fn("p_streamer uuid", "record", "sql", _SPT_ONLY, "s"),
                   "ledger_reinstatement_unmarked": _fn("p_streamer uuid", "boolean", "sql", _SPT_ONLY, "s"),
                   "ledger_reinstatement_record": _fn("p_streamer uuid", "void", "plpgsql", _SPT_ONLY),
                   "ledger_write_offs_open": _fn("p_streamer uuid", "record", "sql", _SPT_ONLY, "s"),
                   "ledger_debt_problem": _fn("p_streamer uuid", "text", "plpgsql", _SPT_ONLY, "s"),
                   "ledger_payout_open": _fn("p_streamer uuid", "boolean", "sql", _SPT_ONLY, "s"),
                   "ledger_payout_stop": _fn("p_streamer uuid", "text", "plpgsql", _SPT_ONLY, "s"),
                   "ledger_payout_batch_stopped": _fn("p_batch bigint", "boolean", "sql", _SPT_ONLY, "s"),
                   "ledger_creator_money": _fn("p_streamer uuid, p_amount bigint", "jsonb", "sql", _SPT_ONLY, "s"),
                   "ledger_creator_reserve_preview": _fn("p_actor uuid, p_streamer uuid, p_amount bigint", "record",
                                                         "plpgsql", _SPT_ONLY, "s"),
                   "ledger_creator_reinstatements_list": _fn(
                       "p_actor uuid, p_streamer uuid, p_limit integer, p_offset integer", "record", "plpgsql", _SPT_ONLY,
                       "s"),
                   "payout_blocks_of": _fn("p_streamers uuid[], p_as_of timestamp with time zone", "record", "plpgsql",
                                           (*_SPT_ONLY, "jit=off"), "s")},
        pins={"ledger_shadow_adjustment_record": "ebdc24664a668b98cb800d4d9e6d80a5",  # md5(prosrc)
              "ledger_creator_reserve_record": "a277deced3411bb932ec79c485d89eff",
              "ledger_payout_restore_confirm": "6c9abd597afd50e0a448b94dcfdac2b3",
              "ledger_creator_reserves_list": "322310f16ed2b790841ba48074852c91",
              "ledger_creator_adjustments_list": "fc1bd4d4cfc449c18d7b569e95ea991d",
              "ledger_payout_restore_state": "a2c4c6c1697a396f88e92d541e492336",
              "ledger_creator_reserve_own": "fb67cf68a85590c1c40fd8fc7d362292",
              "ledger_donation_arrived": "a9d54c9571cb1d90b579ece06aa36548",
              "ledger_creator_reserve_steps": "4620e01879a7917e5ea38447f082ecb4",
              "ledger_owner_records_state": "10100d5c58990a02bc27c371065b208e",
              "ledger_payout_restore_confirmed": "120677e96b259cc90d7fc5ae3a3e4638",
              "ledger_payout_restore_guard": "79465085cf3ced6f7ab98c149551d7a4",
              "ledger_creator_exported_batches": "18bce798e591509dc5cc5c42aa39bddb",
              "ledger_payout_shares": "980fe1128ceff3962a4d1ed2074c270f",
              "ledger_creator_facts": "4bd936e02249b40d6e45e15a9171f7cb",
              "ledger_standing_rejections": "92bc7f62800e399f34082c2e59191319",
              "ledger_not_counting": "3cfd4838d64e29a140b90005aaed9cef",
              "ledger_creator_debts": "6ed90c5a04bd1afd14e06a7f24409910",
              "ledger_reinstatements_due": "8a610ee9c1e91926d57c40f90803b868",
              "ledger_reinstatements_missing": "24ab31e56ae1f4c8bda31ca91b17cad3",
              "ledger_reinstatement_unmarked": "5ece905921c5911b5f3bc9d96095301b",
              "ledger_reinstatement_record": "8e5d56f3897f22e736826a32f2d52ecf",
              "ledger_write_offs_open": "326bfa174e436532dfbcd04fb9de5b40",
              "ledger_debt_problem": "38bb6b5d3dc797d936281039ca535174",
              "ledger_payout_open": "6145a7ee1c0fbe74098ea12e04af8211",
              "ledger_payout_stop": "3d9c4f7ad79222a23e9a30e97d62f22a",
              "ledger_payout_batch_stopped": "1855ad1e6b00181dc8054d5fec4f168d",
              "ledger_creator_money": "ee61e058e1ff60bbc55d1fadb7a28137",
              "ledger_creator_reserve_preview": "ea9be82e793a3871015a743b7f6a2abf",
              "ledger_creator_reinstatements_list": "6be029c456d08a8e97eb64fcdddb2254",
              "payout_blocks_of": "bd860e166f2ecb21a6b4f7af6d5b9514",
              # the same rows and fingerprints, the current evidence read once a call
              "payment_payout_block_rows": "5991ae2d378a70a2f7f5c333a9dd821c",
              "payment_evidence_fp": "1caa9aa70ab95d1857ffd5764bb2aa3f",
              "ledger_adjustments_guard": "b6f3367cdaecc3a788902fddffe1a539",  # from here on: replaced bodies
              "ledger_payout_figures": "a23d1a673df235ce2fac1000cc901195",
              "ledger_payout_batch_problem": "9eebe372f5c676702127280d15f0588a",
              "ledger_payout_batch_close": "3cd76be6ddc934f1dade92d0c2bc8a04",
              "ledger_payout_walk_prepare": "bfe8b31731b4576c8a7b56994226b1f1",
              "ledger_payout_exported": "4efb8333ad8df4814576455e486ea506",
              "ledger_payout_shadow_build": "b04d333fd4839a45d8b966fbfe2b5504",
              "ledger_payout_batch_payment_block": "cb8f5b553ea9a11417e309fae6150e21",
              "payout_blocks_in_force": "a611c56208bb7d6e555de089c21e8c80",
              "ledger_payout_batch_reject": "9656eeef9adffae9cc776aa1e41f46b6",
              "admin_closed_history": "bd27ba6890f9a0782ebed13353b61d87"},
        triggers={**{(t, f"{t}_{suffix}"): spec for t in _RESERVE_STEP_TABLES for suffix, spec in (
                      ("append_only", ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))),
                      ("append_only_truncate", ("ledger_entries_append_only", "BEFORE", "STATEMENT",
                                                frozenset({"TRUNCATE"}))),
                      ("owner_guard", ("ledger_adjustments_guard", "BEFORE", "ROW", frozenset({"INSERT"}))))},
                  **{(t, f"{t}_{suffix}"): spec for t in _DEBT_RECORD_TABLES for suffix, spec in (
                      ("append_only", ("ledger_entries_append_only", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))),
                      ("append_only_truncate", ("ledger_entries_append_only", "BEFORE", "STATEMENT",
                                                frozenset({"TRUNCATE"}))))},
                  **{(t, f"{t}_payout_fence"): ("payout_source_fence", "AFTER", "STATEMENT",
                                                frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE"}))
                     for t in ("ledger_creator_reserve_events", "ledger_payout_instruction_shares",
                               "payment_recovery_events")},
                  **{(t, f"{t}_unconfirmed"): ("ledger_payout_restore_guard", "BEFORE", "ROW", frozenset({"INSERT"}))
                     for t in ("ledger_payout_batches", "ledger_payout_instruction_voids", "ledger_payout_batch_events",
                               "ledger_payout_manifests", "ledger_payout_exports", "ledger_payout_export_deliveries",
                               "payment_payout_clearances", *_DEBT_RECORD_TABLES)}},
        definers=frozenset({"ledger_shadow_adjustment_record", "ledger_creator_reserve_record",
                            "ledger_payout_restore_confirm", "ledger_creator_reserves_list",
                            "ledger_creator_adjustments_list", "ledger_payout_restore_state",
                            "ledger_creator_reserve_own", "ledger_creator_reserve_preview",
                            "ledger_creator_reinstatements_list", "ledger_payout_batch_stopped", "payout_blocks_of"}),
        fn_acls={**{n: frozenset({"hyperchat_app"}) for n in (
                     "ledger_shadow_adjustment_record", "ledger_creator_reserve_record", "ledger_payout_restore_confirm",
                     "ledger_creator_reserves_list", "ledger_creator_adjustments_list", "ledger_payout_restore_state",
                     "ledger_creator_reserve_own", "ledger_creator_reserve_preview", "ledger_creator_reinstatements_list",
                     "ledger_payout_batch_stopped", "admin_closed_history")},  # the last: as in 0114, created again
                 # the figures run with their caller's rights
                 **{n: frozenset({"hyperchat_readonly"}) for n in ("ledger_donation_arrived",
                                                                   "ledger_creator_reserve_steps",
                                                                   "ledger_payout_shares")},
                 **{n: frozenset() for n in ("ledger_owner_records_state", "ledger_payout_restore_confirmed",
                                             "ledger_payout_restore_guard", "ledger_creator_exported_batches",
                                             "ledger_creator_facts", "ledger_standing_rejections", "ledger_not_counting",
                                             "ledger_creator_debts", "ledger_reinstatements_due",
                                             "ledger_reinstatements_missing", "ledger_reinstatement_unmarked",
                                             "ledger_reinstatement_record", "ledger_write_offs_open",
                                             "ledger_debt_problem", "ledger_payout_open",
                                             "ledger_payout_stop", "ledger_creator_money", "payout_blocks_of")}},
        relations={t: {"data": False} for t in (*_RESERVE_STEP_TABLES, *_DEBT_RECORD_TABLES)},
        table_acls={t: {"hyperchat_readonly": ("SELECT",)} for t in (*_RESERVE_STEP_TABLES, *_DEBT_RECORD_TABLES,
                                                                  "ledger_adjustments")},  # the last: unchanged
        column_acls={rel: frozenset((c, "hyperchat_history", "SELECT") for c in cols)
                     for rel, cols in _HISTORY_OWNER_RECORDS.items()},
        owners={"admin_closed_history": "hyperchat_history"},  # unchanged; that role drops it and creates it again
        runtime_rights={t: frozenset() for t in (*_RESERVE_STEP_TABLES, *_DEBT_RECORD_TABLES)},
        holdings={"hyperchat_history": frozenset({
            ("function", f"public.admin_closed_history({_HISTORY_ARGS})", "", "OWNER"), ("schema", "public", "", "USAGE"),
            *(("column", f"public.{rel}", c, "SELECT")
              for rel, cols in {**HISTORY_COLUMNS, **_HISTORY_OWNER_RECORDS}.items() for c in cols)})},
    ),
    "0151": no_payment_delta("monthly reports and agency statements (Q-13): report_settings and report_versions "
                             "(append-only; readonly SELECT only), information-only definers for hyperchat_app and "
                             "hyperchat_ledger that read the ledger and write only report rows and two alert kinds. "
                             "No PAY-15 payment object, role or grant on one changes"),
    "0152": no_payment_delta("a reserved number without any change (Q-138): the payout result import stays postponed "
                             "(Q-26) and is not implemented"),
    "0153": _delta(
        "Q92-G6 (0153): the Stripe reconciler compares the listed STATE of a refund or "
        "dispute with the current signed evidence of its id (exact match; a status 0071 does not know is always a "
        "finding) and keeps Stripe's latest listed state per id in stripe_reconciler_last_seen (owner-owned, written "
        "only by payment_reconciler_record, hyperchat_readonly SELECT; 0097's payout fence trigger, since the block "
        "reads it). A finding stands while it has no owner "
        "resolution, the evidence does not agree and Stripe still shows it. payment_reconciler_record and "
        "payment_payout_block_rows are re-rendered from 0088 with only that test changed (same signatures, owner, "
        "SECURITY DEFINER, search path and EXECUTE). I20's replica applies the same rule from this head on.",
        pins={"payment_reconciler_record": "6d7921dc4c107b50e9d1a061dbf29f15",  # md5(prosrc), computed from 0153
              "payment_payout_block_rows": "ff017d3b0d1115c88594e8ae660f1b67"},
        relations={"stripe_reconciler_last_seen": {"data": True}},
        table_acls={"stripe_reconciler_last_seen": {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"stripe_reconciler_last_seen": frozenset()},
        triggers={("stripe_reconciler_last_seen", "stripe_reconciler_last_seen_payout_fence"): (
            "payout_source_fence", "AFTER", "STATEMENT", frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE"}))},
    ),
    "0154": _delta(
        "creator fee read (0154 on 0102; allocated by the owner 2026-12-20, round 13): ledger_admin_creator_fee is a "
        "new read-only definer (an active admin with a live session, asked of 0122's admin_session_present; EXECUTE "
        "hyperchat_app) giving one creator's fee in force, its "
        "start, and the changes scheduled after it, at one database time. No table, table grant, trigger, role, rate "
        "row, ledger entry, rule or other function changes.",
        functions={"ledger_admin_creator_fee": _fn("p_actor uuid, p_streamer uuid", "record", "plpgsql", _SPT_ONLY,
                                                   volatile="s")},
        pins={"ledger_admin_creator_fee": "738b5a7b58fa59d1b8d39d2217eed166"},  # md5(prosrc), PostgreSQL 17
        definers=frozenset({"ledger_admin_creator_fee"}),
        fn_acls={"ledger_admin_creator_fee": frozenset({"hyperchat_app"})},
    ),
    "0155": _delta(
        "settlement fee and tax evidence (0155 on 0154; allocated by the owner 2026-12-20, round 13, Option A): two "
        "nullable flags per settlement line say whether the provider reported its fee and its tax (NULL = stored "
        "before 0155, never backfilled), and two nullable currencies per discrepancy, written when it is made. "
        "ledger_settlement_row_ok, ledger_settlement_import and ledger_settlement_sync_apply are re-rendered (same "
        "signatures, definers and ACLs) to require and store the flags and the currencies; "
        "ledger_settlement_discrepancies_list is re-created with four more result columns (same signature and ACL); "
        "ledger_admin_settlement_lines is a new read-only definer (an active admin with a live session, asked of 0122's "
        "admin_session_present; EXECUTE hyperchat_app). No "
        "trigger, role, table grant, stored row, ledger entry, payout block or calculation changes.",
        functions={"ledger_admin_settlement_lines": _fn(
            "p_actor uuid, p_provider text, p_ref text, p_limit integer, p_offset integer", "record", "plpgsql",
            _SPT_ONLY, volatile="s")},
        pins={"ledger_settlement_row_ok": "485aafd529f887259877541a66bf4642",  # re-pinned; md5(prosrc), PostgreSQL 17
              "ledger_settlement_import": "f3279d29aa2d6000fced49eb8b72c9d5",
              "ledger_settlement_sync_apply": "27906f920ee56562711ed4006a720d16",
              "ledger_settlement_discrepancies_list": "f6048f95ebff6143d1bb0ff4ddd8a6ac",
              "ledger_admin_settlement_lines": "83547a3d921d727159ff035f6943630e"},
        definers=frozenset({"ledger_admin_settlement_lines"}),
        fn_acls={"ledger_admin_settlement_lines": frozenset({"hyperchat_app"}),
                 "ledger_settlement_discrepancies_list": frozenset({"hyperchat_app"})},  # re-created: re-granted, unchanged
    ),
    "0156": _delta(
        "settlement sync controls (0156 on 0155; owner round 13, 2026-12-20): an authoritative per-provider switch, OFF "
        "BY DEFAULT (no row is seeded). Two append-only owner-owned tables (the switch history and the sync unit's "
        "credential reports; hyperchat_readonly SELECT only); ledger_settlement_sync_switch_set, EXECUTE hyperchat_app, "
        "takes its actor from a required step-up grant and refuses anyone but the owner's named account (0090's "
        "approval policy); ledger_settlement_sync_config_report, EXECUTE hyperchat_settle. The sync's start, apply and "
        "report refuse a disabled provider, the manual request refuses one before any grant, the stale check counts "
        "only an enabled provider (its EXECUTE moves from hyperchat_worker to hyperchat_app, the role the worker process "
        "logs in as), and the overview is re-created with the states as separate columns (same "
        "signatures; overview re-granted to hyperchat_app). admin_closed_history is re-created by its owner "
        "hyperchat_history with the switch as one more source and the output column proof: SELECT on four "
        "more columns, EXECUTE unchanged. Nothing is enabled, read from a provider or paid.",
        functions={"ledger_settlement_sync_switch_set": _fn("p_provider text, p_enabled boolean, p_reason text", "jsonb",
                                                            "plpgsql", _SPT_ONLY),
                   "ledger_settlement_sync_config_report": _fn("p_provider text, p_credentials_present boolean", "jsonb",
                                                               "plpgsql", _SPT_ONLY)},
        pins={"ledger_settlement_sync_switch_set": "f15a03ed0a82762559c62ea7ecde1b35",  # md5(prosrc), PostgreSQL 17
              "ledger_settlement_sync_config_report": "33375f40737967d6fdee4bf83a4ef34e",
              "ledger_settlement_sync_start": "57f3b4d75a72f1192e8f58360b33ef1a",  # re-pinned
              "ledger_settlement_sync_apply": "42302df189eb0b936b37b3685ecdde29",
              "ledger_settlement_sync_report": "06645a94d6d31baf1e342a695db0c486",
              "ledger_settlement_sync_request": "b9db1a19809b54522b70edf15eed5202",
              "ledger_settlement_sync_check_stale": "04298d911fa7d52c2b12f4f8f7f3d461",
              "ledger_settlement_sync_overview": "fc2586b13ee90ae250f65137fa7f8053",
              "admin_closed_history": "03dd5b848aebcf79e7fbfdd7511d7535"},
        triggers={(t, f"{t}_append_only{suffix}"): ("ledger_entries_append_only", "BEFORE", level, frozenset(events))
                  for t in _SYNC_CONTROL_TABLES
                  for suffix, level, events in (("", "ROW", ("UPDATE", "DELETE")), ("_truncate", "STATEMENT", ("TRUNCATE",)))},
        definers=frozenset({"ledger_settlement_sync_switch_set", "ledger_settlement_sync_config_report"}),
        fn_acls={"ledger_settlement_sync_switch_set": frozenset({"hyperchat_app"}),
                 "ledger_settlement_sync_config_report": frozenset({"hyperchat_settle"}),
                 "ledger_settlement_sync_check_stale": frozenset({"hyperchat_settle", "hyperchat_app"}),
                 "ledger_settlement_sync_overview": frozenset({"hyperchat_app"}),  # re-created: re-granted, unchanged
                 "admin_closed_history": frozenset({"hyperchat_app"})},  # the same
        relations={t: {"data": False} for t in _SYNC_CONTROL_TABLES},
        table_acls={t: {"hyperchat_readonly": ("SELECT",)} for t in _SYNC_CONTROL_TABLES},
        runtime_rights={t: frozenset() for t in _SYNC_CONTROL_TABLES},
        column_acls={rel: frozenset((c, "hyperchat_history", "SELECT") for c in cols)
                     for rel, cols in _HISTORY_SWITCH.items()},
        owners={"admin_closed_history": "hyperchat_history"},  # re-created by its owner
        holdings=_history_holdings(HISTORY_COLUMNS_0156),
    ),
    "0157": _delta(
        "Q92-G4 (0157): Razorpay's refunds and disputes are listed and compared as Stripe's are (0088, 0153). The two "
        "monitor definers payment_razorpay_coverage (also hyperchat_readonly) and payment_razorpay_reconciler_record, and "
        "razorpay_reconciler_runs (owner-owned, hyperchat_readonly SELECT, 0097's payout fence: the gate reads it). "
        "payment_payout_block_rows (reconciler_unmatched for Razorpay), payment_payout_gate (its reconciler_gap) and "
        "payment_reconciler_record (Stripe's own findings, the key's mode) are re-rendered with the same signatures, owner "
        "and EXECUTE. I20's replica applies the Razorpay rule. "
        "Q92-G5: payment_owner_reversal_records (owner-owned, append-only, app and hyperchat_readonly SELECT, 0097's "
        "payout fence), written only by the definer payment_owner_reversal_record (app); payment_evidence_rows (a view, "
        "no grant) is what payment_integrity_current, payment_reversal_monitor and evaluation_pending read, so an "
        "owner's record is current evidence. From this head the replicas (the cut, attribution, snapshots, I20) replay "
        "that rule over both tables, and an owner's release ends a finding only when no listing shows its id. "
        "payment_full_check_marks (owner-only, append-only, fenced): both coverage functions ignore every run before the "
        "newest mark, set after a restore. payment_evidence_fp takes the references of the owner's records as well as those "
        "of the signed messages: 0150's text read the messages only, so a reversal no message reported left the "
        "fingerprint as it was.",
        functions={
            "payment_razorpay_coverage": _fn(
                "OUT anchor timestamp with time zone, OUT watermark timestamp with time zone, "
                "OUT again_at timestamp with time zone, OUT gap boolean", "record", "sql", _SPT_ONLY, volatile="s"),
            "payment_razorpay_reconciler_record": _fn(
                "p_items jsonb, p_covered_from timestamp with time zone, p_covered_through timestamp with time zone, "
                "p_error text", "integer", "plpgsql", _SPT_ONLY),
            "payment_owner_reversal_record": _fn(
                "p_donation uuid, p_evidence jsonb, p_shown_at timestamp with time zone, p_digest text, p_reason text, "
                "OUT o_result text, OUT o_recorded integer", "record", "plpgsql", _SPT_ONLY)},
        pins={"payment_reconciler_record": "06fad1aa545694d65124527ad09446ba",  # md5(prosrc), computed from 0157
              "payment_payout_block_rows": "04c3debd40379d0d8f6260eeb814ba19",
              "payment_reversal_monitor": "cf33cf6827e6212a1737edc9cac7646f",
              "payment_stripe_coverage": "fd80512d5daab8ac7b8c974477448b36",
              "payment_owner_reversal_record": "133febd66e441c2eb88444ca477efcda",
              "payment_payout_gate": "91229a0eea7510c721508bc721e3adf2",
              "payment_razorpay_coverage": "f95ce4312cde8022b323129754fc6383",
              "payment_razorpay_reconciler_record": "b44b3d52e2fa453237e246292d664702",
              "payment_evidence_fp": "2bd5a42cc5a7b3341efe6fc8393565dd"},
        definers=frozenset({"payment_razorpay_coverage", "payment_razorpay_reconciler_record",
                            "payment_owner_reversal_record"}),
        fn_acls={"payment_razorpay_coverage": frozenset({"hyperchat_paymonitor", "hyperchat_readonly"}),
                 "payment_razorpay_reconciler_record": frozenset({"hyperchat_paymonitor"}),
                 "payment_owner_reversal_record": frozenset({"hyperchat_app"})},
        relations={"razorpay_reconciler_runs": {"data": False}, "payment_owner_reversal_records": {"data": True},
                   "payment_evidence_rows": {"data": False}, "payment_full_check_marks": {"data": False}},
        table_acls={"razorpay_reconciler_runs": {"hyperchat_readonly": ("SELECT",)},
                    "payment_owner_reversal_records": {"hyperchat_app": ("SELECT",), "hyperchat_readonly": ("SELECT",)},
                    "stripe_reconciler_last_seen": {"hyperchat_app": ("SELECT",), "hyperchat_readonly": ("SELECT",)},
                    "payment_evidence_rows": OWNER_ONLY, "payment_full_check_marks": OWNER_ONLY},
        runtime_rights={t: frozenset() for t in ("razorpay_reconciler_runs", "payment_owner_reversal_records",
                                                 "payment_evidence_rows", "payment_full_check_marks")},
        triggers={**{(t, f"{t}_payout_fence"): ("payout_source_fence", "AFTER", "STATEMENT",
                                                frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE"}))
                     for t in ("razorpay_reconciler_runs", "payment_owner_reversal_records", "payment_full_check_marks")},
                  **{(t, f"{t}_guard"): ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))
                     for t in ("payment_owner_reversal_records", "payment_full_check_marks")},
                  **{(t, f"{t}_guard_truncate"): ("payment_evidence_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))
                     for t in ("payment_owner_reversal_records", "payment_full_check_marks")}},
    ),
    "9159": _delta(
        "9159: a Razorpay dispute the provider only calls \"closed\" blocks its donation until two administrators, two persons, "
        "confirmed what it meant. Four append-only owner-owned tables: the persons behind the accounts (no grant), the "
        "reports, the answers and the answers that ended (single columns for hyperchat_app and hyperchat_readonly, never a "
        "text or a hash), the last three behind the payout fence. payment_provider_current is 0157's view; "
        "payment_integrity_current keeps its columns and shows it with the confirmed outcomes of payment_case_current; both "
        "are readable where payment_integrity_current is. provider_case_report and provider_case_answer (EXECUTE "
        "hyperchat_app, each with its own passkey) are the only writers, and the guard triggers refuse a row without that "
        "grant. recovery_is_outside answers no until the register outside this database exists. "
        "payment_payout_block_rows (two reasons), payment_reversal_monitor (nobody could confirm), "
        "payment_razorpay_reconciler_record and payment_owner_reversal_record (they compare the provider's own word) keep "
        "their signatures, owner and EXECUTE; payment_payout_block_rows also runs with jit off.",
        functions={"payment_payout_block_rows": _fn("", "record", "sql", (*_SPT_ONLY, "jit=off"), "s"),
                   "recovery_is_outside": _fn("p_entry uuid", "boolean", "sql", _SPT_ONLY, "s"),
                   "recovery_outside_at": _fn("p_entry uuid", "timestamp with time zone", "sql", _SPT_ONLY, "s"),
                   "provider_case_persons_problem": _fn("p_first uuid, p_second uuid, p_since timestamp with time zone",
                                                        "text", "sql", _SPT_ONLY, "s"),
                   "provider_case_person_available": _fn("p_reporter uuid, p_since timestamp with time zone", "boolean", "sql", _SPT_ONLY, "s"),
                   "provider_case_fingerprint": _fn("p_ref text", "text", "sql", _SPT_ONLY, "s"),
                   **{f"{t}_record": _fn("", "trigger", "plpgsql", _SPT_ONLY) for t in _CASE_RECORDED},
                   "provider_case_report": _fn(
                       "p_ref text, p_statement text, p_fingerprint text, p_reason text, p_evidence_ref text, "
                       "p_evidence_sha256 text, p_money_moved boolean", "jsonb", "plpgsql", _SPT_ONLY),
                   "provider_case_answer": _fn(
                       "p_report uuid, p_answer text, p_reason text, p_own_check text, p_evidence_sha256 text, "
                       "p_money_moved boolean", "jsonb", "plpgsql", _SPT_ONLY),
                   "provider_case_read": _fn("p_actor uuid, p_ref text", "jsonb", "plpgsql", _SPT_ONLY, "s"),
                   "administrator_person_set": _fn("p_user uuid, p_person text, p_reason text", "uuid", "plpgsql", _SPT_ONLY),
                   "provider_cases_unread": _fn("p_listed text[], p_limit integer", "record", "sql", _SPT_ONLY, "s")},
        pins={"recovery_is_outside": "eae33973ef370566288c4dbd1aa5ea87",  # md5(prosrc), computed from 9159's text
              "recovery_outside_at": "286538411ba7651afa381fa53b37f98c",
              "provider_case_persons_problem": "9b185dabb957d54f7fa12e584623f4ae",
              "provider_case_person_available": "f2e24f9ef783718a57bd93dd95c804b6",
              "provider_case_fingerprint": "669bd61230870734beb59d7c6fa6f51a",
              "administrator_persons_record": "bf7637a74a318c01a12742cc839cce3f",
              "provider_case_reports_record": "fb9da523c02ae8da897077448c94e550",
              "provider_case_answers_record": "4007a11ce942cd7fff98959aa49949a8",
              "provider_case_report": "57df00ca87eee91ff90919c93df2e18d",
              "provider_case_answer": "795fe8950b48eec458f312719b2e3f23",
              "provider_case_read": "e5f9645fcef8c7c672aa0d3a17b15013",
              "administrator_person_set": "946abfdfb0503e4953a4f9b193dcb45a",
              "provider_cases_unread": "620566009b583d79970f8a4f3c1cfd08",
              "payment_payout_block_rows": "29ba945185f82cd9a16d99fbe87d6789",  # re-pinned, and the next three
              "payment_reversal_monitor": "1185797afbf49e2f197de53440d2fc4f",
              "payment_razorpay_reconciler_record": "c3a523ffee914a59b36b96d99a1ce69f",
              "payment_owner_reversal_record": "5599ccd93136cf6d7235508940fae0a1"},
        definers=frozenset({"recovery_is_outside", "recovery_outside_at", "provider_case_persons_problem",
                            "provider_case_person_available", "provider_case_fingerprint", "provider_case_report",
                            "provider_case_answer", "provider_case_read", "administrator_person_set",
                            "provider_cases_unread", *(f"{t}_record" for t in _CASE_RECORDED)}),
        fn_acls={**{n: frozenset({"hyperchat_app"}) for n in ("provider_case_report", "provider_case_answer",
                                                              "provider_case_read")},
                 **{n: frozenset({"hyperchat_app", "hyperchat_readonly"}) for n in ("recovery_is_outside",
                                                                                    "recovery_outside_at")},
                 "provider_cases_unread": frozenset({"hyperchat_paymonitor"}),
                 **{n: frozenset() for n in ("provider_case_persons_problem", "provider_case_person_available",
                                             "provider_case_fingerprint", "administrator_person_set",
                                             *(f"{t}_record" for t in _CASE_RECORDED))}},
        relations={"administrator_persons": {"data": False}, **{t: {"data": True} for t in _CASE_FENCED},
                   "payment_provider_current": {"data": True}, "payment_case_current": {"data": False},
                   "provider_case_proofs": {"data": True}},
        table_acls={**{t: OWNER_ONLY for t in ("administrator_persons", *_CASE_FENCED)},
                    **{v: {"hyperchat_app": ("SELECT",), "hyperchat_readonly": ("SELECT",)}
                       for v in ("payment_provider_current", "payment_case_current", "provider_case_proofs")}},
        column_acls={t: frozenset((c, g, "SELECT") for g, cols in grants.items() for c in cols)
                     for t, grants in _CASE_COLUMNS.items()},
        runtime_rights={t: frozenset() for t in ("administrator_persons", *_CASE_FENCED, "payment_provider_current",
                                                 "payment_case_current", "provider_case_proofs")},
        triggers={**{(t, f"{t}_payout_fence"): ("payout_source_fence", "AFTER", "STATEMENT",
                                                frozenset({"INSERT", "UPDATE", "DELETE", "TRUNCATE"})) for t in _CASE_FENCED},
                  **{(t, f"{t}_guard"): ("payment_evidence_guard", "BEFORE", "ROW", frozenset({"UPDATE", "DELETE"}))
                     for t in ("administrator_persons", *_CASE_FENCED)},
                  **{(t, f"{t}_guard_truncate"): ("payment_evidence_guard", "BEFORE", "STATEMENT", frozenset({"TRUNCATE"}))
                     for t in ("administrator_persons", *_CASE_FENCED)},
                  **{(t, f"{t}_record"): (f"{t}_record", "BEFORE", "ROW", frozenset({"INSERT"})) for t in _CASE_RECORDED}},
    ),
}
EXPECTED_HEADS = tuple(HEAD_DELTAS)  # the heads verify accepts, in revision order
assert list(EXPECTED_HEADS) == sorted(EXPECTED_HEADS) and EXPECTED_HEADS[0] == EXPECTED_HEAD
_ALL_TABLE_PRIVILEGES = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER",
                                   "MAINTAIN"})


def _check_registry(deltas: dict) -> None:
    """Every entry well formed (a malformed registry fails at import, never at a run): all keys present, each value of
    its key's shape, nothing registered twice, and every name or relation a key refers to known at that head."""
    fns, rels, roles = set(FN_EXPECT), set(READ_RELATIONS), set(APP_ROLES)
    rights = set(RIGHTS_RELS)
    for h, d in deltas.items():
        assert d.get("why") and set(d) == {*DELTA_KEYS, "why"}, h
        assert set(d["configs"]) <= set(FN_EXPECT), h  # a config change of a known function
        for name, a in d["adopted"].items():  # an existing function, never one this head creates or one pinned already
            assert set(a) == {"expect", "pin", "acl"} and isinstance(a["acl"], frozenset), (h, name)
            assert name not in fns and name not in d["functions"], (h, name)
        fns |= set(d["functions"]) | set(d["adopted"])
        assert isinstance(d["definers"], frozenset) and d["definers"] <= fns, h
        assert set(d["fn_acls"]) <= fns and all(isinstance(v, frozenset) for v in d["fn_acls"].values()), h
        for rel, spec in d["relations"].items():
            assert rel not in rels and set(spec) == {"data"} and isinstance(spec["data"], bool), (h, rel)
        rels |= set(d["relations"])
        assert isinstance(d["data_reads"], frozenset) and d["data_reads"] <= rels, (h, d["data_reads"])
        rights |= set(d["relations"])
        for rel, g in d["table_acls"].items():  # OWNER_ONLY, or a non-empty {non-owner grantee: non-empty privs}
            assert rel in rights and (g is OWNER_ONLY or (isinstance(g, dict) and g and OWNER not in g and all(
                isinstance(ps, tuple) and ps and set(ps) <= _ALL_TABLE_PRIVILEGES for ps in g.values()))), (h, rel)
        for rel, allowed in d["runtime_rights"].items():
            assert rel in rights and rel != "donations" and isinstance(allowed, frozenset), (h, rel)
        for name, a in d["roles"].items():
            assert name not in roles and set(a) == {"login", "inherit"}, (h, name)
            assert all(isinstance(x, bool) for x in a.values()), (h, name)
        roles |= set(d["roles"])
        assert isinstance(d["schema_usage"], frozenset) and d["schema_usage"] <= roles - {OWNER, MIGRATOR}, h
        assert isinstance(d["memberships"], frozenset) and d["memberships"] <= APPROVED_MEMBERSHIPS and {
            n for e in d["memberships"] for n in e} <= roles, (h, d["memberships"])
        assert set(d["owners"]) <= fns and set(d["owners"].values()) | set(d["holdings"]) <= roles - {OWNER, MIGRATOR}, h
        for rel, entries in d["column_acls"].items():  # N12: (column, grantee, privilege), never the owner
            assert rel in rights and isinstance(entries, frozenset) and all(
                isinstance(e, tuple) and len(e) == 3 and all(isinstance(x, str) and x for x in e)
                and e[1] != OWNER and e[2] in ("SELECT", "INSERT", "UPDATE", "REFERENCES") for e in entries), (h, rel)


_check_registry(HEAD_DELTAS)


@dataclass(frozen=True)
class Expectations:
    """I10's expectations at one head: 0034's values with every delta up to and including that head folded in."""
    head: str
    functions: dict          # name -> _fn(...): FN_EXPECT, the deltas' functions and adopted expects, configs applied
    pins: dict               # name -> md5(prosrc)
    triggers: dict           # (rel, trigger) -> (function, timing, level, events)
    definers: frozenset      # SECURITY DEFINER names (every other expected function must not be one)
    fn_acls: dict            # name -> non-owner EXECUTE holders (absent: owner only)
    table_grants: dict       # rel -> {grantee: privs}: table_acls overrides of _TABLE_GRANTS (OWNER_ONLY -> {})
    read_relations: tuple    # catalog scope: ownership (minus alembic_version) and the row-security refusal
    rights_relations: tuple  # effective rights, explicit table / column ACLs
    trigger_relations: tuple
    no_data: frozenset       # relations no data query may name
    runtime_rights: dict     # rel -> {(grantee, priv)} allowed beyond the owner (donations: DONATION_WRITERS rule)
    roles: dict              # name -> {"login": bool, "inherit": bool | None}
    adopted: frozenset
    schema_usage: frozenset = frozenset(RUNTIME_ROLES)  # I2: the roles holding USAGE on public (0007: the runtime roles)
    column_acl: frozenset = frozenset()  # I6 (N12): {(rel, column, grantee, privilege)}; 0034: COLUMN_ACL_BASELINE
    memberships: frozenset = frozenset()  # Q-87: {(member, role)} required beside owner -> migrator
    holdings: dict = field(default_factory=dict)  # role -> {(kind, object, column, privilege)}: exactly these
    owners: dict = field(default_factory=dict)  # function -> its owner, where that is not hyperchat_owner

    @property
    def owned_relations(self) -> tuple:
        return tuple(r for r in self.read_relations if r != "alembic_version")  # alembic_version: unverified

    def table_acl(self, major: int):
        """The I5 baseline {(rel, grantee, privilege)} for a server major (None: unpinned major). A relation with a
        table_acls entry gets the owner's privileges plus exactly its grants; one with neither stays MISSING."""
        if major not in TABLE_ACL_BASELINE:
            return None
        over = self.table_grants
        if not over:
            return TABLE_ACL_BASELINE[major]
        return frozenset({t for t in TABLE_ACL_BASELINE[major] if t[0] not in over}
                         | {(rel, OWNER, p) for rel in over for p in TABLE_PRIVILEGES[major]}
                         | {(rel, g, p) for rel, gs in over.items() for g, ps in gs.items() for p in ps})


def head_expectations(head: str) -> Expectations:
    """The Expectations of a database head: 0034's, plus every delta up to and including it, in revision order."""
    fns, pins, triggers = dict(FN_EXPECT), dict(FUNCTION_PINS), dict(TRIGGER_PINS)
    definers, fn_acls, grants = frozenset(DEFINER_FUNCTIONS), dict(FN_ACL_BASELINE), {}
    read, rights, trig = list(READ_RELATIONS), list(RIGHTS_RELS), list(TRIGGER_RELS)
    no_data, runtime, adopted = set(), dict(RUNTIME_RIGHTS), set()
    roles = {n: dict(a) for n, a in ROLE_EXPECT.items()}
    usage = frozenset(RUNTIME_ROLES)
    members, holdings, owners = frozenset(), {}, {}
    columns = {}  # rel -> {(column, grantee, privilege)}: COLUMN_ACL_BASELINE (empty at 0034) folded per relation
    for rel, col, g, p in COLUMN_ACL_BASELINE:
        columns.setdefault(rel, set()).add((col, g, p))
    for h, d in HEAD_DELTAS.items():
        fns |= d["functions"]
        pins |= d["pins"]
        triggers |= d["triggers"]
        for name, a in d["adopted"].items():
            fns[name], pins[name], fn_acls[name] = a["expect"], a["pin"], a["acl"]
            adopted.add(name)
        for name, config in d["configs"].items():  # proconfig-only changes (ALTER FUNCTION ... SET)
            fns[name] = {**fns[name], "proconfig": config}
        definers |= d["definers"]
        fn_acls |= d["fn_acls"]
        for rel, spec in d["relations"].items():
            read.append(rel)
            rights.append(rel)
            trig.append(rel)
            if not spec["data"]:
                no_data.add(rel)
        no_data -= d["data_reads"]
        grants |= {rel: {} if g is OWNER_ONLY else dict(g) for rel, g in d["table_acls"].items()}
        runtime |= d["runtime_rights"]
        roles |= {n: dict(a) for n, a in d["roles"].items()}
        usage |= d["schema_usage"]
        columns |= {rel: set(entries) for rel, entries in d["column_acls"].items()}
        members |= d["memberships"]
        holdings |= d["holdings"]
        owners |= d["owners"]
        if h == head:
            return Expectations(h, fns, pins, triggers, definers, fn_acls, grants, tuple(read), tuple(rights),
                                tuple(trig), frozenset(no_data), runtime, roles, frozenset(adopted), usage,
                                frozenset((rel, *e) for rel, es in columns.items() for e in es), members, holdings,
                                owners)
    raise KeyError(head)


def all_heads() -> Expectations:
    """The union over every registered head (nothing is ever removed, so the newest head's): what catalog queries
    read before the database head is classified."""
    return head_expectations(next(reversed(HEAD_DELTAS)))


FN_NAMES_ALL = tuple(sorted(all_heads().functions))
# tables of another area that are in scope for their triggers only (0123): each is compared, and any other is unexpected
PINNED_TRIGGER_ONLY = frozenset(rel for rel, _ in all_heads().triggers) - frozenset(all_heads().trigger_relations)


# ── §6A baseline values (OD-5, owner 2026-11-17): the 0034 values reconciled A = B = C on PG 15.20 / 17.12 (A5a-R2) ──
SCHEMA_OWNER_PIN = "pg_database_owner"  # I1
SCHEMA_ACL_BASELINE = frozenset({("pg_database_owner", "CREATE"), ("pg_database_owner", "USAGE"),  # I2 (no PUBLIC)
                                 *((r, "USAGE") for r in RUNTIME_ROLES)})
TABLE_PRIVILEGES = {15: ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
                    17: ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER", "MAINTAIN")}
_TABLE_GRANTS = {  # I5: the non-owner entries per scoped table (0007 defaults narrowed by 0029 / 0031 / 0032 / 0034)
    "donations": {"hyperchat_app": ("SELECT", "INSERT", "UPDATE", "DELETE"),
                  "hyperchat_worker": ("SELECT", "INSERT", "UPDATE", "DELETE"), "hyperchat_readonly": ("SELECT",)},
    **{t: {"hyperchat_app": ("SELECT", "INSERT"), "hyperchat_readonly": ("SELECT",)} for t in APPEND_ONLY_EVIDENCE},
    **{t: {"hyperchat_app": ("SELECT",), "hyperchat_worker": ("SELECT",), "hyperchat_readonly": ("SELECT",)}
       for t in PROTECTED_TABLES},
}
TABLE_ACL_BASELINE = {  # version-keyed: V-1, the owner's MAINTAIN rows exist on PG17 only (10 extra entries)
    major: frozenset({(rel, OWNER, p) for rel in RIGHTS_RELS for p in privs}
                     | {(rel, g, p) for rel in RIGHTS_RELS for g, ps in _TABLE_GRANTS[rel].items() for p in ps})
    for major, privs in TABLE_PRIVILEGES.items()
}
# COLUMN_ACL_BASELINE (I6) is defined with OWNER_ONLY above: head_expectations folds it (N12)
SCHEMA_PRIVILEGES = ("USAGE", "CREATE")
COLUMN_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "REFERENCES")
# I9 (V-2) is the existing allowed-edge rule: PG15 rolinherit false; PG16+ inherit_option false, set_option true.
# The comparisons A5b implements, declared row by row (plan §6A; the A1 tests gate on this set). Declaring a row
# active is NOT activation: I10_BASELINE_CONFIRMED stays False and no list text changes until A5c.
I10_ACTIVE_COMPARISONS = frozenset({f"I{i}" for i in range(1, 17)})
# what only the pristine PG15 / PG17 derivation can confirm (Phase 2B); until then I10 fails closed
I10_BASELINE_CONFIRMED = False
I10_UNVERIFIED = (  # compared against migration-derived values that Phase 2B must confirm
    "function ACL baseline (signature-exact, derived on pristine PG15 and PG17 at 0034)",
    "migrator -> owner edge inherit_option and set_option (PG16+)",
    "function identity-argument, return-type and proconfig texts",
    "trigger pins (tgtype, args, deferrable, constraint) on pristine catalogs",
)
# comparisons NOT made at all until Phase 2B pins their values: reported whatever I10_BASELINE_CONFIRMED says, so the
# flag alone can never make I10 clean
SKIPPED_COMPARISONS = (
    "schema public exact owner (only pg_database_owner / hyperchat_owner accepted) and ACL",
    "prosrc md5 of set_updated_at and donations_require_eligible_creator",
    "table and column ACL exact pins (only PUBLIC entries and grant options are judged)",
    "alembic_version ownership",
)
_TG_EVENTS = ((4, "INSERT"), (8, "DELETE"), (16, "UPDATE"), (32, "TRUNCATE"))


def decode_tgtype(t: int) -> tuple:
    timing = "INSTEAD" if t & 64 else ("BEFORE" if t & 2 else "AFTER")
    return timing, "ROW" if t & 1 else "STATEMENT", frozenset(e for bit, e in _TG_EVENTS if t & bit)


def _config(entries, each=iter) -> dict:
    return dict(e.split("=", 1) for e in each(entries or ()))


def i10_problems(cat: dict, version: int, admins=frozenset(), work=None, check=None,
                 head: str = "0034") -> tuple[list, list]:
    """§5 over captured catalog rows (pure: unit-testable without PostgreSQL). Returns the structural problems as
    (entity_kind, entity_id, problem, detail) and the baseline components still unverified. `work` is the §2.7.3
    checkpoint (one unit per catalog row and per membership edge visited); `check` the deadline check around each
    accepted atomic sort (Budget.check; derived from a bound Budget.work when omitted)."""
    out = []
    hx, union = head_expectations(head), all_heads()
    fn_expect, fn_pins, trigger_pins = hx.functions, hx.pins, hx.triggers
    fn_names, definers = tuple(sorted(fn_expect)), hx.definers
    app_roles = union.roles  # every role any head registers: never an approved administrator, attributes checked
    tick = work or (lambda n=1: None)
    chk = check or getattr(getattr(work, "__self__", None), "check", None) or (lambda: None)

    def each(items):
        return _each(items, tick)

    def sort(items):  # the accepted bounded atomic sort: charged first, checked before and after
        n = len(items)
        tick(n * max(1, n.bit_length()))
        chk()
        result = sorted(items)
        chk()
        return result

    def flag(kind, entity, problem, **extra):
        out.append((kind, str(entity), problem, extra))

    # P1: the catalog was read over every head's scope; a later head's relation or adopted function is expected
    # absent here, and its rows (it may exist already, e.g. an adopted function) are out of this head's scope
    ahead_rels = set(union.read_relations) - set(hx.read_relations)
    ahead_fns = union.adopted - hx.adopted
    if ahead_rels or ahead_fns:
        by_rel, by_fn = ("relations", "table_rights", "column_rights", "table_acl", "column_acl", "triggers",
                         "rules"), (
            "function_rights", "function_acl", "functions")
        cat = {**cat, **{k: [r for r in each(cat[k]) if r["rel"] not in ahead_rels] for k in by_rel},
               **{k: [r for r in each(cat[k]) if r["name"] not in ahead_fns] for k in by_fn}}

    roles = {r["name"]: r for r in each(cat["roles"])}
    by_oid = {r["oid"]: r["name"] for r in each(cat["roles"])}
    bootstrap = {n for n, r in each(roles.items()) if r["oid"] == 10}
    approved = {a for a in each(admins) if a in roles and a not in app_roles}  # C36: never an application role
    trusted = bootstrap | approved
    predefined = {n for n, r in each(roles.items()) if n.startswith("pg_") and r["oid"] < 16384}
    supers = {n for n, r in each(roles.items()) if r["super"]}

    # §5.1: application-role attributes first, then other superusers
    for name, want in app_roles.items():
        r = roles.get(name)
        if r is None:
            if name in hx.roles:  # a later head's role is expected absent; present early, it is still checked
                flag("role", name, "role_attribute:missing")
            continue
        for attr, col in ROLE_ATTRS.items():
            if r[attr]:
                flag("role", name, f"role_attribute:{col}")
        if bool(r["login"]) != want["login"]:
            flag("role", name, "role_attribute:rolcanlogin")
    for name, want in app_roles.items():  # roles.sql: the migrator NOINHERIT (the PG15 path rule); others pinned
        if want["inherit"] is not None and name in roles and bool(roles[name]["inherit"]) != want["inherit"]:
            flag("role", name, "role_attribute:rolinherit")
    for n in each(sort([x for x in each(supers) if x not in trusted and x not in app_roles])):
        flag("role", n, "unexpected_superuser")

    # §5.2: default-deny membership edges
    edges = []
    for m in each(cat["members"]):
        member, role = by_oid.get(m["member"]), by_oid.get(m["role"])
        if member is None or role is None:
            flag("role", f"{m['member']}->{m['role']}", "role_edge:unknown_oid")
            continue
        edges.append((member, role, m))
        if (member, role) == (MIGRATOR, OWNER):
            if m["admin_option"]:
                flag("role", MIGRATOR, "admin_option")
            if version >= 160000 and (m["set_option"] is not True or m["inherit_option"] is not False):
                flag("role", MIGRATOR, f"role_edge:{member}->{role}")
            continue
        if (member in predefined and role in predefined) or member in trusted:
            continue
        # Q-87: the designed edge with exactly its options; PG15 has none (and the owner inherits), so never there
        if (member, role) in hx.memberships and version >= 160000 and (
                m["admin_option"], m["inherit_option"], m["set_option"]) == (False, False, True):
            continue
        flag("role", member, f"role_edge:{member}->{role}")
    for member, role in sorted(hx.memberships - {(a, b) for a, b, _ in each(edges)}):
        flag("role", member, f"role_edge_missing:{member}->{role}")

    out_edges = defaultdict(list)  # member -> its edges, built once (same edges, same order as before)
    for member, role, m in each(edges):
        out_edges[member].append((role, m))

    def reach(start, how):
        seen, todo = set(), [start]
        while todo:
            node = todo.pop()
            for role, m in each(out_edges[node]):  # a checkpoint per edge actually examined
                if role in seen:
                    continue
                if how == "set":
                    ok = m["set_option"] if version >= 160000 else True
                else:  # PG16+: the edge's inherit_option; PG15: the member's rolinherit
                    ok = m["inherit_option"] if version >= 160000 else roles[node]["inherit"]
                if ok:
                    seen.add(role)
                    todo.append(role)
        return seen

    for pr in each(sort([n for n in each(roles) if n not in trusted and n not in predefined])):
        got = reach(pr, "set")
        for x in each(reach(pr, "inherit")):  # admin_path: any path counts (SET alone suffices)
            got.add(x)
        for a in each(sort([x for x in each(got) if x in trusted])):  # built and emitted under checkpoints
            flag("role", pr, f"admin_path:{pr}->{a}")
        if pr not in (OWNER, MIGRATOR) and (OWNER in got or MIGRATOR in got):
            flag("role", pr, "owner_path")
        for r in each(sort([x for x in each(got) if x in predefined])):
            flag("role", pr, f"predefined_role_path:{r}")
    if cat["database_owner"] != OWNER:
        flag("database", "current", "database_owner", owner=cat["database_owner"])

    # §5.3 ownership
    active = I10_ACTIVE_COMPARISONS  # §6A rows whose comparison A5b implemented (never emitted while inactive)
    rels = {r["rel"]: r for r in each(cat["relations"])}
    for rel in (*hx.owned_relations, *(("alembic_version",) if "I7" in active else ())):
        r = rels.get(rel)
        if r is None or r["owner"] != OWNER:
            flag("relation", rel, f"ownership:{rel}", owner=r and r["owner"])
        if r is not None and r["kind"] != RELATION_KINDS.get(rel, "r"):
            flag("relation", rel, f"relation_kind:{rel}", relkind=r["kind"])
    if "I1" in active:
        if cat["schema_owner"] != SCHEMA_OWNER_PIN:  # the exact pinned owner replaces the candidate set
            flag("schema", "public", "ownership:schema_public", owner=cat["schema_owner"])
    elif cat["schema_owner"] not in SCHEMA_OWNER_CANDIDATES:
        flag("schema", "public", "ownership:schema_public", owner=cat["schema_owner"])

    # §5.4 (a) effective rights; owners, trusted, predefined and (already flagged) superusers are exempt
    class _Skip:  # trusted | predefined | supers | {OWNER}, tested without building the union
        def __contains__(self, n):
            return n in trusted or n in predefined or n in supers or n == OWNER
    skip = _Skip()
    shown = lambda n: "PUBLIC" if n == "public" else n  # noqa: E731
    # the writers' donations rights at this head: its registered ACL (0059 drops DELETE), else 0007's
    writes = hx.table_grants.get("donations", _TABLE_GRANTS["donations"])
    for row in each(cat["table_rights"]):
        role, rel, priv = row["role"], row["rel"], row["priv"]
        if role in skip:
            continue
        if rel == "donations":
            if not (role in DONATION_WRITERS and priv in ("INSERT", "UPDATE", "DELETE")
                    and priv in writes.get(role, ())):
                flag("table", rel, f"donations_write:{priv}:{shown(role)}")
        elif (role, priv) not in hx.runtime_rights.get(rel, ()):  # 0034: app INSERT on the evidence tables
            flag("table", rel, f"table_{priv.lower()}_granted:{shown(role)}")
    for row in each(cat["column_rights"]):
        role, rel, col, priv = row["role"], row["rel"], row["col"], row["priv"]
        if role in skip:
            continue
        if rel == "donations":
            if not (role in DONATION_WRITERS and priv in ("INSERT", "UPDATE")):  # writer columns: owner item 6
                flag("table", rel, f"donations_column_write:{priv}:{col}:{shown(role)}")
        elif (role, priv) not in hx.runtime_rights.get(rel, ()) and (rel, col, role, priv) not in hx.column_acl:
            flag("table", rel, f"column_{priv.lower()}_granted:{col}:{shown(role)}")  # N12: the head's column grants

    fns = defaultdict(list)
    for f in each(cat["functions"]):
        fns[f["name"]].append(f)

    def sig(name):
        return f"{name}({fns[name][0]['args'] if fns.get(name) else fn_expect[name]['args']})"

    holders = defaultdict(set)
    for row in each(cat["function_rights"]):
        role, name = row["role"], row["name"]
        holders[name].add(shown(role))
        base = hx.fn_acls.get(name, frozenset())
        if role in skip or "PUBLIC" in base or shown(role) in base:
            continue
        flag("function", name, f"function_acl:{sig(name)}:{shown(role)}:EXECUTE")
    for name, base in sorted(hx.fn_acls.items()):
        for grantee in sorted(base - holders[name]):
            flag("function", name, f"function_acl_missing:{sig(name)}:{grantee}")
    for row in each(cat["schema_create"]):
        if row["role"] not in skip:
            flag("schema", "public", f"schema_create:{shown(row['role'])}")

    # §5.4 (b) explicit ACL entries (is_grantable always selected)
    entries = defaultdict(set)
    for row in each(cat["function_acl"]):
        owner = fns[row["name"]][0]["owner"] if fns.get(row["name"]) else OWNER
        if row["grantee"] != owner:
            entries[row["name"]].add((row["grantee"], row["privilege"], bool(row["grantable"])))
    for name in fn_names:
        base = {(g, "EXECUTE") for g in hx.fn_acls.get(name, ())}
        for grantee, priv, grantable in each(sort(entries.get(name, set()))):
            if grantable:
                flag("function", name, f"grant_option:{sig(name)}:{grantee}")
            if (grantee, priv) in base:
                continue
            if grantee == "PUBLIC":
                flag("function", name, f"public_function_execute:{sig(name)}")
                flag("function", name, "public_execute")  # kept from the reviewed code (§5.7)
            else:
                flag("function", name, f"function_acl:{sig(name)}:{grantee}:{priv}")
        present = {(g, p) for g, p, _ in each(entries.get(name, ()))}
        for grantee, priv in sorted(x for x in base if x not in present):  # base: the fixed baseline (<= 2)
            flag("function", name, f"function_acl_missing:{sig(name)}:{grantee}")
    for row in each(cat["schema_acl"]):
        if row["grantee"] == "PUBLIC" and row["privilege"] == "CREATE":
            flag("schema", "public", "public_schema_create")
        if row["grantable"] and row["grantee"] != cat["schema_owner"]:
            flag("schema", "public", f"grant_option:schema_public:{row['grantee']}")
    for row in each(cat["table_acl"]):
        owner = (rels.get(row["rel"]) or {}).get("owner", OWNER)
        if row["grantee"] == "PUBLIC":
            flag("table", row["rel"], f"public_table_{row['privilege'].lower()}")
        if row["grantable"] and row["grantee"] != owner:
            flag("table", row["rel"], f"grant_option:{row['rel']}:{row['grantee']}")
    for row in each(cat["column_acl"]):
        if row["grantee"] == "PUBLIC":
            flag("table", row["rel"], f"public_column_{row['privilege'].lower()}:{row['col']}")
        if row["grantable"]:
            flag("table", row["rel"], f"grant_option:{row['rel']}.{row['col']}:{row['grantee']}")

    # §5.7 OD-11 addendum: explicit ACL entries against the OD-5 baseline (I2 schema, I5 tables, I6 columns).
    # PUBLIC entries and grant options keep the codes above; an altered entry is the missing + unexpected pair.
    extra_unverified = []
    major = version // 10000

    def acl_entries(rows, obj_of, names, label):
        """(object -> {(grantee, privilege)}) from captured rows; unreadable rows refuse the report (acl_unreadable)."""
        seen, out_ = set(), defaultdict(set)
        for row in each(rows):
            g, p, gr = row.get("grantee"), row.get("privilege"), row.get("grantable")
            obj = obj_of(row)
            if not isinstance(g, str) or not g or p not in names or not isinstance(gr, bool) or (obj, g, p) in seen:
                raise Refused(f"acl_unreadable: {label(row)}")
            seen.add((obj, g, p))
            if g != "PUBLIC":
                out_[obj].add((g, p))
        return out_

    def compare(kind, entity, family, key, observed, expected):
        """key: the object text inside the code (schema_public, <rel>, <rel>.<col>); entity: the finding's entity."""
        for g, p in each(sort(observed - expected)):
            flag(kind, entity, f"{family}:{key}:{g}:{p}")
        for g, p in each(sort(expected - observed)):
            flag(kind, entity, f"{family}_missing:{key}:{g}:{p}")

    if "I2" in active:
        got = acl_entries(cat["schema_acl"], lambda r: "schema_public", SCHEMA_PRIVILEGES, lambda r: "schema public")
        compare("schema", "public", "schema_acl", "schema_public", got.get("schema_public", set()),
                set(SCHEMA_ACL_BASELINE) | {(r, "USAGE") for r in hx.schema_usage})
    if "I5" in active:
        table_acl = hx.table_acl(major)
        if table_acl is None:  # fail closed on an unpinned major: no value is guessed
            extra_unverified.append(f"table ACL baseline for server_version_num {version} (unpinned major)")
        else:
            got = acl_entries(cat["table_acl"], lambda r: r.get("rel"), TABLE_PRIVILEGES[major],
                              lambda r: f"table {r.get('rel')}")
            base = {}  # Part B correction 1: a plain dict, so an absent relation is a MISSING baseline, never {}
            for rel, g, p in each(table_acl):
                base.setdefault(rel, set()).add((g, p))
            for rel in hx.rights_relations:
                if rel not in base:
                    # No tuples == missing configuration (an owner-only relation is stated by table_acls OWNER_ONLY,
                    # which still yields the owner's rows). Fail closed: nothing is compared for this relation (not
                    # even an empty catalog), and I10 stays unverified for it.
                    extra_unverified.append(f"table ACL baseline missing for {rel}")
                    continue
                compare("table", rel, "table_acl", rel, got.get(rel, set()), base[rel])
    if "I6" in active:
        got = acl_entries(cat["column_acl"], lambda r: (r.get("rel"), r.get("col")), COLUMN_PRIVILEGES,
                          lambda r: f"column {r.get('rel')}.{r.get('col')}")
        base = defaultdict(set)
        for rel, col, g, p in each(sort(hx.column_acl)):  # N12: head-aware (0054: column UPDATE grants)
            base[(rel, col)].add((g, p))
        for rel, col in each(sort(set(got) | set(base))):
            if rel in hx.rights_relations:
                compare("table", rel, "column_acl", f"{rel}.{col}", got.get((rel, col), set()), base[(rel, col)])

    # Q-87: a role with registered holdings owns and is granted exactly these in the whole database, nothing earlier
    held = defaultdict(set)
    for row in each(cat["holdings"]):
        held[row["role"]].add((row["kind"], row["object"], row["col"], row["privilege"]))
        if row["grantable"]:
            flag("role", row["role"], f"grant_option:{row['kind']}:{row['object']}:{row['role']}")
    for name in sorted(union.holdings):
        want = hx.holdings.get(name, frozenset())
        for entry in each(sort(held[name] - want)):
            flag("role", name, "role_holding:" + ":".join((name, *entry)))
        for entry in sorted(want - held[name]):
            flag("role", name, "role_holding_missing:" + ":".join((name, *entry)))

    # §5.5 triggers: exact binding; any other trigger on these relations is unexpected. A PINNED_TRIGGER_ONLY table is out
    # of scope before the head that registers its triggers
    later = PINNED_TRIGGER_ONLY - {rel for rel, _ in trigger_pins}
    live = {(t["rel"], t["name"]): t for t in each(cat["triggers"]) if t["rel"] not in later}
    for key, (fn, timing, level, events) in sorted(trigger_pins.items()):
        t, entity = live.get(key), ".".join(key)
        if t is None:
            flag("trigger", entity, "trigger_binding:missing")
            continue
        checks = {
            "function": (t["fn_schema"], t["fn_name"], t["fn_args"]) == ("public", fn, ""),
            "type": decode_tgtype(t["tgtype"]) == (timing, level, events),
            "enabled": t["enabled"] == "O",
            "when": bool(t["no_qual"]),
            "args": t["tgnargs"] == 0 and not t["tgargs"],
            "constraint": not (t["deferrable"] or t["initdeferred"] or t["is_constraint"]),
            "columns": not t["update_cols"],
        }
        for field_, good in checks.items():
            if not good:
                flag("trigger", entity, f"trigger_binding:{field_}")
    for key in each(sort([k for k in each(live) if k not in trigger_pins])):
        flag("trigger", ".".join(key), "unexpected_trigger")
    # 6a-2.11 rewrite rules: none is expected at any head, so any rule but a view's ON SELECT "_RETURN" (its
    # definition, never a redirect) is flagged: an INSTEAD / ALSO rule could reroute writes past every trigger
    for rel, name in each(sort([(r["rel"], r["name"]) for r in each(cat["rules"])
                                if not (r["name"] == "_RETURN" and r["event"] == "1" and r["kind"] in ("v", "m"))])):
        flag("rule", f"{rel}.{name}", f"unexpected_rule:{rel}:{name}")
    for r in each(cat["rules"]):
        if r["name"] == "_RETURN" and r["rel"] in VIEW_DEFINITIONS and \
                " ".join((r.get("definition") or "").split()) != VIEW_DEFINITIONS[r["rel"]]:
            flag("rule", r["rel"], f"view_definition:{r['rel']}")

    # §5.5 functions: exactly one row per name, every column pinned
    for name in fn_names:
        exp, rows = fn_expect[name], fns.get(name, [])
        if not rows:
            flag("function", name, "missing")
            continue
        if len(rows) > 1:
            flag("function", name, "overloaded", count=len(rows))
            continue
        f = rows[0]
        pins = {"args": exp["args"], "returns": exp["returns"], "lanname": exp["lanname"], "prokind": "f",
                "provolatile": exp["provolatile"], "proparallel": "u", "proisstrict": exp.get("strict", False),
                "proleakproof": False, "schema": "public"}
        for col, want in pins.items():
            if f[col] != want:
                flag("function", name, f"function_attr:{col}")
        if bool(f["prosecdef"]) != (name in definers):
            flag("function", name, "security")
        if f["owner"] != hx.owners.get(name, OWNER):
            flag("function", name, f"ownership:{name}")
        src = fn_pins.get(name, UNVERIFIED)
        if name in PIN_ROWS and PIN_ROWS[name] not in active:
            src = UNVERIFIED  # I3 / I4: pinned by OD-5, compared only once their row is active
        if src is not UNVERIFIED and f["src"] != src:
            flag("function", name, "body_drift")
        if not f["no_bin"]:
            flag("function", name, "function_attr:probin")
        got, want = _config(f["proconfig"], each), _config(exp["proconfig"], each)
        if got.get("search_path") != want.get("search_path"):
            flag("function", name, "search_path")
        if "lock_timeout" in want and got.get("lock_timeout") != want["lock_timeout"]:
            flag("function", name, "lock_timeout")
        rest = lambda c: {k: x for k, x in each(c.items()) if k not in ("search_path", "lock_timeout")}  # noqa: E731
        if rest(got) != rest(want) or ("lock_timeout" in got and "lock_timeout" not in want):
            flag("function", name, "function_attr:proconfig")
    unique = {(k, e, pr, canonical(x)): (k, e, pr, x) for k, e, pr, x in each(out)}  # (a) and (b) may name one problem
    return [x for x in each(unique.values())], [*([] if I10_BASELINE_CONFIRMED else I10_UNVERIFIED),
                                                 *SKIPPED_COMPARISONS, *extra_unverified]


# ── the verifier ──────────────────────────────────────────────────────────────────────────────────────────────────

class Verifier:
    provider_rows, case_reports = None, {}  # 9159, set by load(): the provider's own rows, the reports by dispute
    smode = None  # OD-2 (0085): the Stripe dispute mode, set by load(); None at earlier heads and in unit fixtures

    def __init__(self, cur, first: dict, scope_kind: str, scope_id: str | None, *, budget=None,
                 admins=frozenset(), admin_list_sha256: str | None = None):
        self.cur, self.first = cur, first
        self.budget = budget or _NoBudget()
        self.admins, self.admin_list_sha256 = frozenset(admins), admin_list_sha256
        self.scope_kind, self.scope_id = scope_kind, scope_id
        self.findings: list[Finding] = []
        self.c_v: datetime = first["c_v"]
        self.all_events: list[dict] = []          # revision 7: every evidence event (load())
        self.events_by_ref: dict = {}
        self.chain_valid = True                   # set by state_event_chain() (I18) before classify()

    def add(self, invariant, cls, kind, entity, /, **detail):  # positional-only: detail may carry "kind" (I16)
        self.findings.append(Finding(invariant, cls, kind, str(entity), detail))

    # ── load ──
    def load(self):
        q = lambda sql, p=None: _select(self.cur, sql, p)  # noqa: E731
        major = self.first["server_version_num"] // 10000
        if major not in TABLE_PRIVILEGES:  # U-5 (A5b): the effective-rights question and the I10 baselines are pinned
            raise Refused(f"unsupported PostgreSQL major {major}: I10 is pinned for 15 and 17 only")  # for 15 / 17 only
        # §5.6, before any financial read: any row security or policy refuses the whole report
        union, head = all_heads(), self.first.get("head", EXPECTED_HEAD)
        scoped = set(head_expectations(head).read_relations) if head in HEAD_DELTAS else None  # None: every row
        self.relations = q(CAT_RELATIONS, {"rels": list(union.read_relations)})
        for r in sorted(self.relations, key=lambda r: r["rel"]):
            if (scoped is None or r["rel"] in scoped) and (r["rls"] or r["force_rls"] or r["policy"]):
                raise Refused(f"row_security: {r['rel']}")
        tick, each = self.budget.work, self.budget.each  # every pass over retained rows is checkpointed
        self.donations = {r["id"]: r for r in each(q(DONATIONS))}
        self.streamers = {r["id"] for r in each(q(STREAMERS))}
        self.totals = {(r["streamer_id"], r["donator_name_lower"]): r["total_amount"] for r in each(q(TOTALS))}
        self.history = q(HISTORY)
        self.reversals = {r["donation_id"]: r for r in each(q(REVERSALS))}
        self.current = defaultdict(list)
        for r in q(CURRENT):
            tick()
            self.current[r["donation_id"]].append(r)
        self.evidence = defaultdict(list)
        self.owner_rows = head in HEAD_DELTAS and head >= "0157"  # Q92-G5: the owner's records are evidence too
        for r in q(self.stmt(EVIDENCE)):
            tick()
            self.evidence[r["donation_id"]].append(r)
        self.evals = {r["donation_id"]: r for r in each(q(EVALUATIONS))}
        self.all_events = q(self.stmt(ALL_EVENTS))
        if head in HEAD_DELTAS and head >= "9159":
            self.provider_rows, self.case_reports = defaultdict(list), defaultdict(list)
            for r in each(q(PROVIDER_CURRENT)):
                self.provider_rows[r["donation_id"]].append(r)
            for r in each(q(CASE_REPORTS)):
                self.case_reports[r["dispute_ref"]].append(r)
                if r["answer"] == "confirmed":  # an answer, its end and its proof outside change the evidence too
                    self.evidence[r["donation_id"]] += [
                        {"donation_id": r["donation_id"], "provider_ref": r["dispute_ref"], "kind": "dispute", "recorded_at": t}
                        for t in (r["answered_at"], r["ended_at"], r["outside_at"]) if t is not None]
        self.stripe_snaps = q(STRIPE_SNAPSHOTS) if head in HEAD_DELTAS and head >= "0085" else []
        at_0088 = head in HEAD_DELTAS and head >= "0088"
        self.blocks_at = at_0088  # I20 reads the view in its phase, after I10 (a broken definer would abort here)
        self.findings_rows = q(RECONCILER_FINDINGS) if at_0088 else []  # I20's 8th reason (0088)
        self.last_seen = ({r["provider_ref"]: r for r in each(q(RECONCILER_LAST_SEEN))}  # 0153: that reason's new rule
                          if head in HEAD_DELTAS and head >= "0153" else None)
        self.alert_gaps = q(self.stmt(ALERT_GAPS)) if at_0088 else []  # I21
        self.adoption_gaps = q(ADOPTION_GAPS) if at_0088 else []  # I22
        self.events_by_ref = defaultdict(list)
        for e in self.all_events:
            tick()
            self.events_by_ref[e["provider_ref"]].append(e)
        states = q(STATE)
        if len(states) != 1:
            raise Refused("the accounting state row is missing or duplicated")
        self.state, self.mode = states[0]["state"], states[0]["dispute_mode"]
        # OD-2 (0085): the Stripe mode; None at earlier heads, where a Stripe donation was refunds-only and its
        # fingerprint and evaluation row carried the global mode
        self.smode = states[0].get("stripe_dispute_mode")
        self.events = q(EVENTS)
        self.runs = {r["id"]: r for r in each(q(RUNS))}
        self.by_donation = defaultdict(list)
        for h in self.history:
            tick()
            self.by_donation[h["donation_id"]].append(h)
        relevant = self.budget.sort(self.budget.collect(self.evals, self.current, self.reversals, self.evidence))
        relevant = [d for d in each(relevant) if d in self.donations]
        self.fp = {m: {r["id"]: r["fp"] for r in each(q(FP_NOW, {"mode": m, "ids": relevant}))}
                   for m in ("hold", "apply")}
        names, rels = {"names": sorted(union.functions)}, {"rels": list(union.rights_relations)}
        members = CAT_MEMBERS_16 if self.first["server_version_num"] >= 160000 else CAT_MEMBERS_15
        table_rights = CAT_TABLE_RIGHTS_17 if self.first["server_version_num"] // 10000 >= 17 else CAT_TABLE_RIGHTS
        self.catalog = {
            "roles": q(CAT_ROLES), "members": q(members),
            "database_owner": (q(CAT_DATABASE) or [{"owner": None}])[0]["owner"],
            "relations": self.relations, "schema_owner": (q(CAT_SCHEMA) or [{"owner": None}])[0]["owner"],
            "table_rights": q(table_rights, rels), "column_rights": q(CAT_COLUMN_RIGHTS, rels),
            "function_rights": q(CAT_FUNCTION_RIGHTS, names), "schema_create": q(CAT_SCHEMA_CREATE),
            "function_acl": q(CAT_FUNCTION_ACL, names), "schema_acl": q(CAT_SCHEMA_ACL),
            "table_acl": q(CAT_TABLE_ACL, rels), "column_acl": q(CAT_COLUMN_ACL, rels),
            "triggers": q(CAT_TRIGGERS, {"rels": [*union.trigger_relations, *sorted(PINNED_TRIGGER_ONLY)]}),
            "rules": q(CAT_RULES, {"rels": list(union.read_relations)}),
            "functions": q(CAT_FUNCTIONS, names), "holdings": q(CAT_HOLDINGS, {"roles": sorted(union.holdings)}),
        }

    def in_scope_donation(self, did: str, streamer_id: str | None = None) -> bool:
        if self.scope_kind == "full":
            return True
        if self.scope_kind == "donation":
            return did == self.scope_id
        sid = streamer_id or (self.donations.get(did) or {}).get("streamer_id")
        return sid == self.scope_id

    def in_scope_bucket(self, streamer_id: str) -> bool:
        return self.scope_kind == "full" or (self.scope_kind == "creator" and streamer_id == self.scope_id)

    def stmt(self, sql: str) -> str:
        """The form of an evidence statement at this head (WITH_OWNER from 0157)."""
        return WITH_OWNER[sql] if getattr(self, "owner_rows", False) else sql

    def cut_rows(self, did: str, cut) -> list[dict]:
        return _select(self.cur, self.stmt(CUT_ROWS), {"d": did, "cut": cut})

    def fp_at(self, did: str, cut, mode: str) -> str:
        return _select(self.cur, self.stmt(FP_CUT), {"d": did, "cut": cut, "mode": mode})[0]["fp"]

    def evidence_cuts(self, did: str) -> list:
        """Decision 4: every evidence state the donation's refs ever had, from empty to the latest."""
        return ["-infinity", *(r["recorded_at"] for r in self.budget.each(_select(
            self.cur, self.stmt(EVIDENCE_CUTS), {"d": did}))), "infinity"]

    def ref_events(self, did: str) -> dict:
        """Every append-only event of the donation's refs, by ref."""
        out = defaultdict(list)
        for e in self.budget.each(_select(self.cur, self.stmt(REF_EVENTS), {"d": did})):
            out[e["provider_ref"]].append(e)
        return out

    def raw_events(self, did: str, ref: str) -> list[dict]:
        """Revision 7 §2.1: every recorded event of one stored ref, any donation, attribution or status."""
        lost = [{"kind": "dispute", "provider_ref": ref, "provider_payment_id": r["payment_id"], "donation_id": r["donation_id"],
                 "match_type": "payment", "phase": r["phase"], "status": "lost", "amount_paise": r["amount_paise"],
                 "currency": r["currency"], "amount_deducted_paise": r["amount_paise"]}  # 9159: confirmed by two people
                for r in self.budget.each(self.case_reports.get(ref, ()))
                if (r["answer"], r["statement"]) == ("confirmed", "dispute_lost_in_full")]
        return [*self.events_by_ref.get(ref, []), *lost] if lost else self.events_by_ref.get(ref, [])

    def outcome_row(self, row, cut=None) -> tuple[dict, str | None]:
        return outcome_of(row, self.case_reports.get(row["provider_ref"], ()),
                          self.events_by_ref.get(row["provider_ref"], ()), cut, self.budget.each)

    def conceivable_fps(self, did: str, modes) -> tuple[str, object]:
        """Decision 5 / A1: the fingerprints of every evidence state the donation could have had under some commit
        order, under each mode: ("ok", fps). Revision 7 keeps the cause of an incomplete enumeration:
        ("over_bound", bound detail) or ("replica_failed", None) when 0034's fingerprint is not reproduced."""
        by_ref = self.ref_events(did)
        for ref, evs in self.budget.each(self.budget.sort(by_ref.items())):
            if len(evs) > MAX_REF_EVENTS:
                return "over_bound", {"bound": "ref_events", "ref": ref, "events": len(evs)}
        # the combination product is built incrementally: each ref is expanded only while the product can still
        # be in bound (its own expansion stops once its states alone prove it is not); exact up to the bound
        per_ref, combinations = [], len(modes)
        for ref, evs in self.budget.each(by_ref.items()):
            states = outcome_states(ref_states(evs, did, self.budget.each, limit=ENUMERATION_BOUND // combinations),
                                    self.case_reports.get(ref, ()))
            per_ref.append(states)
            combinations *= len(states)
            if combinations > ENUMERATION_BOUND:  # inclusive: exactly 4 096 stays in bound
                return "over_bound", {"bound": "combinations", "combinations": combinations}
        sets = [{"mode": m, "rows": [r for r in combo if r is not None]}
                for m in modes for combo in self.budget.each(itertools.product(*per_ref))]
        mode_now = self.mode_of(self.donations.get(did))
        sets.append({"mode": mode_now, "rows": [{k: r[k] for k in (*ROW_FIELDS, "conflicting")}
                                                 for r in self.budget.each(self.current.get(did, []))]})
        self.budget.check()
        payload = json.dumps(sets, default=str)  # accepted atomic: <= ENUMERATION_BOUND + 1 sets, checked around it
        self.budget.check()
        fps = [r["fp"] for r in self.budget.each(_select(self.cur, FP_SETS, {"d": did, "sets": payload}))]
        if fps[-1] != self.fp[mode_now].get(did):
            return "replica_failed", None
        return "ok", self.budget.collect(itertools.islice(fps, len(fps) - 1))

    def near_cuts(self, did: str, t) -> list:
        """The evidence states within the D-15 margin of a row stamped t."""
        cuts = {e["recorded_at"] for e in self.budget.each(self.evidence.get(did, ()))
                if t - MARGIN < e["recorded_at"] <= t + MARGIN}
        cuts.add(t - MARGIN)
        return self.budget.sort(cuts)

    # CR-2 / Decisions 2-3: 0034 stamps are transaction starts and commit times are unbounded, so no historical mode
    # is chosen or excluded by timestamp proximity; a mode is excluded only by a rule the core enforces. The guard
    # changes the mode only while off / frozen, so an active period's mode is its activation event's to_mode.
    def stripe_mode_of(self, d) -> bool:
        """OD-2 (0085): the donation's mode is the Stripe mode (a Stripe donation, at a head with the column)."""
        return self.smode is not None and accounting.stripe_payment((d or {}).get("provider_payment_id"))

    def mode_of(self, d) -> str:
        """The mode the donation's fingerprint and evaluation row carry (its gateway's)."""
        return self.smode if self.stripe_mode_of(d) else self.mode

    def eval_mode(self, d) -> str:
        """The mode the donation is evaluated under (accounting.gateway_mode: Stripe 'hold' before 0085)."""
        return accounting.gateway_mode(d, self.mode, self.smode)

    @staticmethod
    def _mode_keys(stripe: bool) -> tuple[str, str]:
        return ("from_stripe_mode", "to_stripe_mode") if stripe else ("from_mode", "to_mode")

    def initial_mode(self, stripe: bool = False) -> str:
        f, _ = self._mode_keys(stripe)
        return self.events[0].get(f, "hold") if self.events else (self.smode if stripe else self.mode)

    def period_modes(self, stripe: bool = False) -> list[tuple]:
        """(start, end, mode) of every active period, the mode fixed by its activation event."""
        _, t = self._mode_keys(stripe)
        modes = {e["id"]: e.get(t, "hold") for e in self.budget.each(self.events)}
        return [(a, end, modes[aid]) for a, end, aid in self.budget.each(self.periods())]

    def every_mode(self, stripe: bool = False) -> set:
        """Every mode the state ever had: the possibilities for a keep (allowed active or frozen)."""
        _, t = self._mode_keys(stripe)
        modes = {e.get(t, "hold") for e in self.budget.each(self.events)}
        modes.add(self.initial_mode(stripe))
        return modes

    def row_modes(self, names_dispute: bool, stripe: bool = False) -> set:
        """The modes an active-only clear row could have been written under: every active period's mode (on an
        invalid I18 chain, the universe {hold, apply}: revision 7 §2.1 step 4), minus hold when its refs name a
        dispute (the core refuses a clear result in hold while a lost dispute is current, and the refs are exactly
        the counted refunds and lost disputes, so a named dispute was lost and current)."""
        if self.chain_valid:
            modes = {m for _, _, m in self.budget.each(self.period_modes(stripe))} or {self.initial_mode(stripe)}
        else:
            modes = {"hold", "apply"}
        if names_dispute:
            modes.discard("hold")
        return modes

    # ── I18: the accounting state event chain (revision 7 §2.5) ──
    def state_event_chain(self):
        """Replay the transitions in id order (commit order). Any defect is structural and suspends mode-dependent
        I12-H conclusions (chain_valid = False)."""
        problems = []
        f5 = self.smode is not None  # 0085 (W3 F-5): a mode may change with the state, out of off / frozen
        prev = ("off", "hold", "hold")  # the 0034 migration's state row (the Stripe mode: hold, 0085's default)
        for i, e in enumerate(self.events):
            self.budget.work()  # §2.7.3 checkpoint
            f = (e["from_state"], e["from_mode"], e.get("from_stripe_mode", "hold"))
            t = (e["to_state"], e["to_mode"], e.get("to_stripe_mode", "hold"))
            modes_moved = f[1] != t[1] or f[2] != t[2]
            if not (f[0] in STATES and t[0] in STATES and {f[1], t[1], f[2], t[2]} <= set(MODES)):
                rule = "vocabulary"
            elif f != prev:
                rule = "initial" if i == 0 else "link"
            elif f == t:
                rule = "noop"
            elif (f[1] != t[1] and f[2] != t[2]) or (not f5 and f[0] != t[0] and modes_moved):
                rule = "simultaneous"  # both gateways' modes at once (OD-2), or state with mode before 0085
            elif f[0] != t[0] and (f[0], t[0]) not in LEGAL_STATE_PAIRS:
                rule = "transition"
            elif modes_moved and f[0] not in ("off", "frozen"):
                rule = "mode_change"
            else:
                rule = None
            if rule:
                problems.append((rule, e["id"]))
            prev = t
        if (prev != (self.state, self.mode, self.smode or "hold")):
            problems.append(("final" if self.events else "initial", None))
        for rule, eid in self.budget.each(problems):
            self.add("I18", "structural", "accounting_state", "state", problem="state_event_chain:" + rule, event=eid)
        self.chain_valid = not problems

    # ── I16 / I17: evidence attribution and provider refund snapshots (revision 7 §2.3-§2.4) ──
    def owners(self) -> dict:
        """provider_payment_id -> the V2 donation that completed it (unique: donations_provider_payment_key)."""
        return {d["provider_payment_id"]: d for d in self.budget.each(self.donations.values())
                if d["v2"] and d["payment_status"] == "success" and d["provider_payment_id"]}

    def evidence_attribution(self):
        owners = self.owners()
        refs = self.budget.sort(self.events_by_ref.items())
        each = self.budget.each
        for ref, evs in each(refs):
            w = max(each(counted(evs, each)[0]), key=_rank_key)  # §2.7.3: checkpointed inside one hot ref's scan
            a = owners.get(w["provider_payment_id"])
            base = {"ref": ref, "payment": w["provider_payment_id"], "account": w["account"],
                    "source_ids": [w["id"]], "kind": w["kind"], "status": w["status"],
                    "amount_paise": w["amount_paise"], "deducted_paise": w["amount_deducted_paise"],
                    "currency": w["currency"]}
            if a is not None and self.in_scope_donation(a["id"]):
                if w["account"] != a["payment_account"]:
                    self.add("I16", "evidence_attribution", "donation", a["id"], reason="account_mismatch", **base)
                elif w["donation_id"] is None:
                    if (w["kind"], w["status"]) in COUNTED:
                        self.add("I16", "evidence_attribution", "donation", a["id"], reason="unattributed", **base)
                elif w["donation_id"] != a["id"]:
                    self.add("I16", "evidence_attribution", "donation", a["id"], reason="wrong_donation",
                             stored_donation=w["donation_id"], **base)
            if len({(v["account"], v["provider_payment_id"], v["kind"]) for v in each(evs)}) > 1:
                named = self.budget.sort({owners[v["provider_payment_id"]]["id"] for v in each(evs)
                                          if v["provider_payment_id"] in owners
                                          and owners[v["provider_payment_id"]]["payment_account"] == v["account"]})
                for did in each(named):
                    if not self.in_scope_donation(did):
                        continue
                    o = self.donations[did]
                    self.add("I16", "evidence_attribution", "donation", did, reason="ref_identity_conflict", ref=ref,
                             payment=o["provider_payment_id"], account=o["payment_account"],
                             source_ids=self.budget.sort([v["id"] for v in each(evs)]), versions=len(evs))

    def refund_snapshots(self):
        snaps, refunds, every = defaultdict(list), defaultdict(list), defaultdict(list)
        each = self.budget.each
        for e in each(self.all_events):
            every[(e["account"], e["provider_payment_id"])].append(e)
            if e["snapshot"] is not None:
                snaps[(e["account"], e["provider_payment_id"])].append(e)
        for o in each(getattr(self, "stripe_snaps", ())):  # 0085: Stripe's cumulative charge snapshots
            snaps[(o["account"], o["provider_payment_id"])].append(o)
        for ref, evs in each(self.events_by_ref.items()):
            w = max(each(counted(evs, each)[0]), key=_rank_key)
            if w["kind"] == "refund" and w["status"] in ("processed", "pending"):
                refunds[(w["account"], w["provider_payment_id"])].append(w)
        owners = self.budget.sort(self.owners().items())
        for payment, a in each(owners):
            if self.in_scope_donation(a["id"]):
                key = (a["payment_account"], payment)
                self.snapshot_one(a, snaps.get(key, []),
                                  self.budget.sort(refunds.get(key, []), key=lambda w: w["provider_ref"]),
                                  every.get(key, []))

    # ── I20-I22 (0088, the W4 follow-up gate before Stripe apply or any V2 payout) ──
    def blocks_replica(self) -> dict:
        """I20: payment_payout_block_rows (0084, 0085's 7th reason) replayed from what the verifier read: a multiset
        {(donation, reason, amount at risk): count} for every paid V2 donation in scope."""
        out = defaultdict(int)
        snaps, findings, signed = defaultdict(list), defaultdict(list), defaultdict(list)
        last_seen = getattr(self, "last_seen", None)
        for o in self.budget.each(getattr(self, "stripe_snaps", ())):
            snaps[o["provider_payment_id"]].append(o)
        for f in self.budget.each(getattr(self, "findings_rows", ())):
            findings[f["provider_payment_id"]].append(f)
        for e in self.budget.each(self.all_events):
            if e.get("provider") == "stripe":
                signed[e["provider_ref"]].append(e)

        def covered(f):  # 0088 (D1): signed evidence of the same id covering the finding's amount and currency
            return any(e["amount_paise"] is not None and e["amount_paise"] >= f["amount"]
                       and e["currency"] == f["currency"] for e in signed.get(f["provider_ref"], ()))

        def agrees(f):  # 0153 (_agrees): the current evidence of the id, attributed or not, is exactly the listed state
            events = self.events_by_ref.get(f["provider_ref"], ())
            stripe = f["provider_ref"].startswith(("re_", "pyr_", "du_", "dp_"))
            if not events or stripe and any(e["provider"] != "stripe" for e in self.budget.each(events)):
                return False
            events, held = counted(events, self.budget.each)
            now = max(self.budget.each(events), key=_rank_key)
            top = _rank_key(now)[:2]
            clash = held or _conflicting(e for e in self.budget.each(events) if _rank_key(e)[:2] == top)
            seen = last_seen.get(f["provider_ref"])
            listed_deduction = seen["deducted"] if seen else None  # 0157's column; NULL before it
            if not stripe:  # 0157 (_rz_unmatched): exactly the listed state, or an event Razorpay made after the listing
                # (both: of this payment and its donation)
                its = (self.donations.get(now["donation_id"]) or {}).get("provider_payment_id")
                return not clash and now["provider_payment_id"] == its == f["provider_payment_id"] and (
                    now["amount_deducted_paise"] == listed_deduction and all(now[k] == f[w] for k, w in (("kind", "kind"), ("status", "provider_status"), ("phase", "phase"),
                                                    ("amount_paise", "amount"), ("currency", "currency")))
                    or bool(seen and now["provider_event_at"] and now["provider_event_at"] > seen["seen_at"]))
            listed = ((None, stripe_integrity.REFUND_STATUS.get(f["provider_status"])) if f["kind"] == "refund"
                      else stripe_integrity.DISPUTE_STATUS.get(f["provider_status"], (None, None)))
            return (listed[1] is not None and (now["kind"], now["phase"], now["status"]) == (f["kind"], *listed)
                    and now["currency"] == f["currency"] and now["amount_paise"] is not None
                    and now["amount_paise"] >= f["amount"]
                    # 0157 (_same_deduction): none listed says nothing; Stripe's is all or 0, and 0 or none is held
                    and listed_deduction in (None, now["amount_deducted_paise"])
                    and not clash)

        def stands(f):
            if last_seen is None:  # before 0153
                return not f["resolved"] and not covered(f)
            seen = last_seen.get(f["provider_ref"])
            # 0157 (_released): an owner's release counts only while the provider's latest listing says nothing of the id
            released = f["resolved"] and (seen is None or not getattr(self, "owner_rows", False))
            return (not released and not agrees(f)
                    and (seen is None or all(seen[k] == f[k] for k in ("provider_status", "phase", "amount", "currency"))))
        for did, d in self.budget.each(self.budget.sort(self.donations.items())):
            if not (d["v2"] and d["payment_status"] == "success") or not self.in_scope_donation(did):
                continue
            pid, captured = d["provider_payment_id"], accounting.captured_paise(d)
            rows = self.current.get(did, [])
            own = [r for r in self.budget.each(rows) if r["provider_payment_id"] == pid]
            for r in self.budget.each(own):
                if r["kind"] == "dispute" and r["status"] in ("open", "under_review", "action_required"):
                    reason = ("inquiry_open" if r["phase"] == "retrieval" else "chargeback_appeal"
                              if r["phase"] in ("pre_arbitration", "arbitration") else "chargeback_open")
                    out[(did, reason, 0 if reason == "inquiry_open" else captured)] += 1
                elif r["kind"] == "refund" and r["status"] == "pending":
                    amount = r["amount_paise"] if r["amount_paise"] is not None else captured
                    out[(did, "refund_pending", min(amount, captured))] += 1
            if self.provider_rows is not None:  # 9159: "closed" is no outcome until two people and the proof say so
                for r in self.budget.each(self.provider_rows.get(did, ())):
                    reason = self.outcome_row(r)[1]
                    if reason and r["provider_payment_id"] == pid:
                        out[(did, reason, captured)] += 1
            rev = self.reversals.get(did)
            if rev and rev["hold"] is not None:
                out[(did, "accounting_hold", max(captured - rev["applied"], 0))] += 1
            ev = self.evals.get(did)
            if rows and (ev is None or ev["evidence_fp"] != self.fp[self.mode_of(d)].get(did)):
                out[(did, "evaluation_pending", captured)] += 1
            if d["payment_account"] == "stripe":
                evidence = sum(r["amount_paise"] or 0 for r in own
                               if r["kind"] == "refund" and r["status"] in ("processed", "pending"))
                if any(o["currency"] != d["currency"] or o["snapshot"] > evidence for o in snaps.get(pid, ())):
                    out[(did, "reconciliation_mismatch", captured)] += 1
            if any(stands(f) for f in findings.get(pid, ())):  # Stripe's, and from 0157 Razorpay's
                out[(did, "reconciler_unmatched", captured)] += 1
        return out

    def payout_blocks(self):
        """I20 (structural): the blocks view equals its replica. I21 (attention): a Stripe evidence fact the
        reversal monitor should have alerted (0084's keys and 7-day window) has no alert. I22 (structural): pending
        Stripe evidence of a paid donation's PaymentIntent was never adopted (0071's completion adoption)."""
        # the view is SELECT * FROM payment_payout_block_rows() (an owner definer): read only on a structurally sound
        # catalog, so an I10 defect (an owner or grant change) stays a finding, never a refused run
        sound = not any(f.invariant == "I10" and f.cls == "structural" and f.detail.get("problem") != "baseline_unverified"
                        for f in self.findings)  # the pre-activation baseline marker is not a defect
        if getattr(self, "blocks_at", False) and sound:
            view = defaultdict(int)
            for r in self.budget.each(_select(self.cur, BLOCKS_VIEW)):
                if self.in_scope_donation(r["donation_id"]):
                    view[(r["donation_id"], r["reason"], r["amount"])] += 1
            mine = self.blocks_replica()
            for did in self.budget.each(self.budget.sort({k[0] for k in (*view, *mine)})):
                v = sorted((k[1], k[2], n) for k, n in view.items() if k[0] == did)
                m = sorted((k[1], k[2], n) for k, n in mine.items() if k[0] == did)
                if v != m:
                    self.add("I20", "structural", "donation", did, problem="blocks_replica_mismatch",
                             view=[list(x) for x in v], replica=[list(x) for x in m])
        for g in self.budget.each(self.alert_gaps):
            if g["donation_id"] is None or self.in_scope_donation(g["donation_id"]):
                self.add("I21", "alert_gap", "alert", g["ref"], alert_kind=g["kind"],
                         **({"donation": g["donation_id"]} if g["donation_id"] else {}))
        for g in self.budget.each(self.adoption_gaps):
            if self.in_scope_donation(g["donation_id"]):
                self.add("I22", "structural", "donation", g["donation_id"], problem="pending_not_adopted",
                         webhook_event=g["webhook_event_id"])

    def snapshot_one(self, a, observations, refund_rows, events=()):
        """§2.4 for one V2 donation: the candidate set, the whole-chronology regression, refund-side exclusions and
        the S / P / Q comparison. Uncertainty is attention and a write blocker, never clean."""
        did, cur = a["id"], a["currency"]
        each = self.budget.each  # §2.7.3: one unit per item of every scan below, as it runs
        add = lambda reason, **x: self.add("I17", "refund_snapshot_mismatch", "donation", did,  # noqa: E731
                                           reason=reason, **x)
        if cur not in PRODUCER_CURRENCIES:  # §2.4.1: I17 compares nothing for A
            add("unsupported_currency", subject="donation", donation_currency=cur)
            return

        def unit(c):
            return ("currency_unknown" if c is None else "unsupported_currency" if c not in PRODUCER_CURRENCIES
                    else "currency_mismatch" if c != cur else "comparable")
        processed = pending = 0
        excluded = []
        for w in each(refund_rows):
            why = "amount_unknown" if w["amount_paise"] is None else unit(w["currency"])
            if why != "comparable":
                excluded.append((w, why))
            elif w["status"] == "processed":
                processed += w["amount_paise"]
            else:
                pending += w["amount_paise"]
        # the whole comparable, dated chronology (revision 6 §2.4.4): any strictly-ordered decrease
        groups = defaultdict(list)
        for o in each(observations):
            if o["provider_event_at"] is not None and unit(o["currency"]) == "comparable":
                groups[o["provider_event_at"]].append(o)
        top, first, count = None, None, 0
        for t in each(self.budget.sort(groups)):
            low = min(each(groups[t]), key=lambda o: (o["snapshot"], o["id"]))
            if top is not None and top["snapshot"] > low["snapshot"]:
                count += 1
                first = first or (top, low)
            high = max(each(groups[t]), key=lambda o: (o["snapshot"], o["id"]))
            top = high if top is None or high["snapshot"] > top["snapshot"] else top
        if first:
            e, f = first
            add("snapshot_regression", subject="snapshot", source_ids=[e["id"], f["id"]], earlier_id=e["id"],
                earlier_at=e["provider_event_at"], earlier_paise=e["snapshot"], later_id=f["id"],
                later_at=f["provider_event_at"], later_paise=f["snapshot"], regressions=count)
        # the candidate set: the top provider time plus every undated observation (revision 5 §2.4.3)
        t_max = None  # the latest provider time, found incrementally (no eager max over the observations)
        for o in each(observations):
            if o["provider_event_at"] is not None and (t_max is None or o["provider_event_at"] > t_max):
                t_max = o["provider_event_at"]
        cands = [o for o in each(observations) if o["provider_event_at"] is None or o["provider_event_at"] == t_max]
        # informational only (never read by the predicate or the gates)
        diag = {"snapshot_at": t_max} if t_max is not None else {}
        superseded = self.budget.sort([o["id"] for o in each(observations) if t_max is not None
                                       and o["provider_event_at"] is not None and o["provider_event_at"] < t_max
                                       and unit(o["currency"]) != "comparable"])
        if superseded:
            diag["superseded_incomparable"] = superseded
        if t_max is not None:
            diag["newer_unsnapshotted_events"] = sum(1 for e in each(events) if e["snapshot"] is None
                                                     and e["provider_event_at"] is not None
                                                     and e["provider_event_at"] > t_max)
        s_value = None
        if cands:
            ids = self.budget.sort([o["id"] for o in each(cands)])
            if any(unit(o["currency"]) != "comparable" for o in each(cands)):
                add("snapshot_unit_conflict", subject="snapshot", source_ids=ids,
                    members=[{"id": o["id"], "unit_status": unit(o["currency"]), "currency": o["currency"],
                              "value": o["snapshot"]} for o in each(self.budget.sort(cands, key=lambda o: o["id"]))],
                    **diag)
            elif len({o["snapshot"] for o in each(cands)}) > 1:
                add("snapshot_conflict", subject="snapshot", source_ids=ids, **diag)
            else:
                s_value = cands[0]["snapshot"]
        if s_value is not None and s_value != processed:
            reason = ("pending_refunds" if s_value <= processed + pending and s_value > processed
                      else "missing_refund_evidence" if s_value > processed else "snapshot_behind")
            if reason == "snapshot_behind":  # §2.4.5: both times reported
                latest = None  # incrementally, as above
                for w in each(refund_rows):
                    if w["status"] == "processed" and w["amount_paise"] is not None \
                            and unit(w["currency"]) == "comparable" and w["provider_event_at"] is not None \
                            and (latest is None or w["provider_event_at"] > latest):
                        latest = w["provider_event_at"]
                diag["diag_latest_processed_refund_at"] = latest
            add(reason, subject="snapshot", source_ids=self.budget.sort([o["id"] for o in each(cands)]),
                snapshot_paise=s_value,
                processed_paise=processed, pending_paise=pending, **({"conditional": True} if excluded else {}),
                **diag)
        for w, why in each(excluded):
            extra = {"refund_currency": w["currency"]} if why in ("currency_mismatch", "unsupported_currency") else {}
            if why == "currency_mismatch":
                extra["donation_currency"] = cur
            if s_value is not None and s_value == processed:
                extra["conditional_match"] = True
            add(why, subject="refund", ref=w["provider_ref"], source_ids=[w["id"]], **extra)

    # ── I10: triggers, function security and pins, ACLs, grants ──
    def i10(self):
        problems, unverified = i10_problems(self.catalog, self.first["server_version_num"], self.admins,
                                            work=self.budget.work, check=self.budget.check,
                                            head=self.first.get("head", EXPECTED_HEAD))
        for kind, entity, problem, extra in self.budget.each(problems):  # the emission is checkpointed too
            self.add("I10", "structural", kind, entity, problem=problem, **extra)
        if unverified:  # fail closed: an unconfirmed baseline is never clean (Phase 2B pins it)
            self.add("I10", "structural", "baseline", "i10", problem="baseline_unverified", components=unverified,
                     schema_owner=self.catalog["schema_owner"])

    # ── I1, I2, I5, I7, I8, I11, I15: per donation ──
    def per_donation(self):
        for did, d in self.donations.items():
            self.budget.work()  # §2.7.3 checkpoint
            if not self.in_scope_donation(did):
                continue
            ceiling = d["creditable_inr"] if d["creditable_inr"] is not None else d["amount_inr"]
            ok1 = (d["credited_inr"] is not None and ceiling is not None and d["amount_inr"] is not None
                   and Decimal(0) <= d["credited_inr"] <= ceiling <= d["amount_inr"])
            if not ok1:
                self.add("I1", "structural", "donation", did, credited=d["credited_inr"], ceiling=ceiling,
                         amount_inr=d["amount_inr"])
            if d["credited_inr"] != d["writer_target"]:
                self.add("I2", "structural", "donation", did, credited=d["credited_inr"], target=d["writer_target"])
            if d["credited_inr"] is not None and d["credited_inr"] > 0 \
                    and (d["streamer_id"], d["name_lower"]) not in self.totals:
                self.add("I5", "structural", "donation", did, credited=d["credited_inr"])
            rev = self.reversals.get(did)
            has_acct_history = any(h["cause"] in ACCOUNTING_CAUSES
                                   for h in self.budget.each(self.by_donation.get(did, ())))
            if not d["v2"] and (rev is not None or has_acct_history or did in self.evals):
                self.add("I8", "structural", "donation", did, reversal=rev is not None,
                         accounting_history=has_acct_history, evaluation=did in self.evals)
            if rev is not None:
                captured = int((d["amount"] * 100).to_integral_value())
                if not (0 <= rev["applied"] <= rev["captured_paise"] == captured):
                    self.add("I11", "structural", "donation", did, applied=rev["applied"],
                             captured_paise=rev["captured_paise"], captured=captured)
                if rev["hold"] is not None and rev["hold"] not in HOLD_CODES:
                    self.add("I11", "structural", "donation", did, hold=rev["hold"])
                if not all(x in FLAG_CODES for x in self.budget.each(rev["flags"] or ())):  # set(flags) <= codes
                    self.add("I11", "structural", "donation", did, flags=self.budget.sort(rev["flags"]))
            applied = rev["applied"] if rev else 0
            python = accounting.reversed_inr(d, applied) if d["amount"] and d["amount"] > 0 else Decimal("0.00")
            if Decimal(d["reversed_inr_sql"]) != python:
                self.add("I15", "structural", "donation", did, sql=d["reversed_inr_sql"], python=python)

    # ── I3, I3-O, I4, I9, I14: per donation history; I6, I7: per bucket (Erratum 1) ──
    def chains(self):
        for did, rows in self.by_donation.items():
            self.budget.work()  # §2.7.3 checkpoint
            d = self.donations.get(did)
            if d is None:
                self.orphan(did, rows)
                continue
            if not self.in_scope_donation(did):
                continue
            self.credit_chain("I3", did, rows, d["credited_inr"])
            for h in self.budget.each(rows):
                if (h["streamer_id"], h["donator_name_lower"]) != (d["streamer_id"], d["name_lower"]):
                    self.add("I9", "structural", "history", h["id"], donation=did)
            self.reversal_chain(did, rows)
            seen = defaultdict(int)
            for h in self.budget.each(rows):
                if h["cause"] in ACCOUNTING_CAUSES:
                    seen[h["txid"]] += 1
            for txid, n in self.budget.each(seen.items()):
                if n > 1:
                    self.add("I14", "structural", "donation", did, txid=txid, rows=n)
        for did, d in self.donations.items():
            self.budget.work()  # §2.7.3 checkpoint
            if self.in_scope_donation(did) and d["credited_inr"] and d["credited_inr"] > 0 \
                    and did not in self.by_donation:
                self.add("I3", "structural", "donation", did, problem="credited_without_history")
        self.buckets()

    def credit_chain(self, inv, did, rows, credited) -> bool:
        ok = bool(rows) and rows[0]["credited_before"] == 0
        for prev, cur in self.budget.each(zip(rows, itertools.islice(rows, 1, None))):
            ok = ok and cur["credited_before"] == prev["credited_after"]
        ok = ok and all(h["delta_inr"] == h["credited_after"] - h["credited_before"] for h in self.budget.each(rows))
        if credited is not None:
            ok = ok and rows[-1]["credited_after"] == credited
        if not ok:
            self.add(inv, "structural", "donation", did, problem="credit_chain")
        return ok

    def reversal_chain(self, did, rows):
        rev = self.reversals.get(did)
        prev_rev, prev_hold = 0, None
        for h in self.budget.each(rows):
            before = _paise(h["reversed_before_paise"])
            after = _paise(h["reversed_after_paise"])
            if before != prev_rev or (h["reversed_before_paise"] is not None and h["hold_before"] != prev_hold):
                self.add("I4", "structural", "history", h["id"], donation=did, problem="reversal_link")
            if h["cause"] in ("writer", "backfill", "hold") and after != before:
                self.add("I4", "structural", "history", h["id"], donation=did, problem="reversal_changed_by_" +
                         h["cause"])
            if h["cause"] == "manual" and h["evidence_refs"] is None and after != before and not _is_resolve_both(h):
                self.add("I4", "structural", "history", h["id"], donation=did, problem="keep_changed_reversal")
            if h["cause"] == "revert" and (after != 0 or h["hold_after"] is not None):
                self.add("I4", "structural", "history", h["id"], donation=did, problem="revert_not_zero")
            prev_rev = after
            prev_hold = h["hold_after"] if h["reversed_after_paise"] is not None else prev_hold
        applied, hold = (rev["applied"], rev["hold"]) if rev else (0, None)
        if prev_rev != applied or prev_hold != hold:  # a hold without the history that set it is a violation too
            self.add("I4", "structural", "donation", did, problem="reversal_state", applied=applied,
                     history=prev_rev)

    def orphan(self, did, rows):
        buckets = {(h["streamer_id"], h["donator_name_lower"]) for h in self.budget.each(rows)}
        sid = rows[0]["streamer_id"]
        if not self.in_scope_bucket(sid) and not (self.scope_kind == "donation" and did == self.scope_id):
            return
        if len(buckets) > 1:
            self.add("I9", "structural", "orphan", did, problem="orphan_moved_bucket", buckets=len(buckets))
            return
        if sid not in self.streamers:
            return  # deleted-creator bucket: excluded and counted (buckets())
        net = sum(h["delta_inr"] for h in self.budget.each(rows))
        chain_ok = self.credit_chain("I3-O", did, rows, None)
        if chain_ok and (net != 0 or rows[-1]["credited_after"] != 0):
            self.add("I3-O", "structural", "orphan", did, net=net, last=rows[-1]["credited_after"])

    def buckets(self):
        writer = defaultdict(list)
        all_rows = defaultdict(list)
        for h in self.history:
            self.budget.work()  # §2.7.3 checkpoint
            key = (h["streamer_id"], h["donator_name_lower"])
            all_rows[key].append(h)
            if h["cause"] == "writer":
                writer[key].append(h)
        self.excluded, self.baselines = [], []
        self.orphan_buckets = self.orphan_rows = 0
        credited = defaultdict(Decimal)
        for d in self.donations.values():
            self.budget.work()  # §2.7.3 checkpoint
            credited[(d["streamer_id"], d["name_lower"])] += d["credited_inr"] or 0
        for key in self.budget.each(self.budget.sort(self.budget.collect(all_rows, self.totals, credited))):
            sid = key[0]
            if not self.in_scope_bucket(sid):
                continue
            bucket = _bucket_key(*key)
            if sid not in self.streamers:
                rows = all_rows.get(key, [])
                each = self.budget.each
                acct = sum(1 for h in each(rows) if h["cause"] in ACCOUNTING_CAUSES)
                net = sum((h["delta_inr"] for h in each(rows)), Decimal(0))
                self.orphan_buckets += 1
                self.orphan_rows += len(rows)
                self.excluded.append({"bucket": bucket, "rows": len(rows), "net_credit": net,
                                      "accounting_rows": acct,
                                      "first": min((h["created_at"] for h in each(rows)), default=None),
                                      "last": max((h["created_at"] for h in each(rows)), default=None)})
                if acct:
                    self.add("Erratum-1", "deleted_creator_with_accounting_history", "bucket", bucket, rows=acct)
                if net != 0:
                    self.add("Erratum-1", "excluded_bucket_net_credit", "bucket", bucket, net_credit=net)
                continue
            w = writer.get(key, [])
            for prev, cur in self.budget.each(zip(w, itertools.islice(w, 1, None))):
                if cur["total_after"] != prev["total_after"] + cur["delta_inr"]:
                    self.add("I6", "structural", "history", cur["id"], bucket=bucket, problem="P1")
            total = self.totals.get(key)
            if w:
                if total is None or total != w[-1]["total_after"]:
                    self.add("I6", "structural", "bucket", bucket, problem="P2", total=total,
                             last=w[-1]["total_after"])
                self.baselines.append({"bucket": bucket, "baseline": w[0]["total_after"] - w[0]["delta_inr"]})
            if total is not None:
                if credited[key] > total:
                    self.add("I7", "structural", "bucket", bucket, credited=credited[key], total=total)

    # ── D-10 runs ──
    def runs_check(self):
        used = defaultdict(set)
        for h in self.history:
            self.budget.work()  # §2.7.3 checkpoint
            if h["run_id"] is not None:
                used[h["run_id"]].add(h["donation_id"])
        for ev in self.evals.values():
            self.budget.work()  # §2.7.3 checkpoint
            if ev["ack_run"] is not None:
                used[ev["ack_run"]].add(ev["donation_id"])
        def relevant(rid) -> bool:  # a scoped report judges only the runs its donations used
            return self.scope_kind == "full" or any(self.in_scope_donation(d)
                                                    for d in self.budget.each(used.get(rid, ())))

        self.valid_runs = {}
        for rid, run in self.runs.items():
            self.budget.work()  # §2.7.3 checkpoint
            kind, info = parse_scope(run["scope"], run["created_at"], self.budget.each)
            if kind == "valid":
                self.valid_runs[rid] = info
            if not relevant(rid):
                continue
            if kind == "malformed":  # referenced or not (S4)
                self.add("D-10", "audit_integrity", "run", rid, problem="malformed_scope")
            elif kind == "unscoped":
                if rid in used:  # S2 / S3: a used run without scope, by history or an acknowledgement
                    self.add("D-10", "audit_integrity", "run", rid, problem="unscoped_used_run")
                else:  # S1
                    self.add("D-10", "unscoped_unused_run", "run", rid)
        for rid in self.budget.each(self.budget.sort([r for r in self.budget.each(used) if r not in self.runs])):
            if relevant(rid):
                self.add("D-10", "audit_integrity", "run", rid, problem="missing_run")
        for h in self.history:
            self.budget.work()  # §2.7.3 checkpoint
            if h["cause"] not in ("manual", "activation", "revert") or h["run_id"] not in self.runs \
                    or not self.in_scope_donation(h["donation_id"], h["streamer_id"]):
                continue
            kind = "both" if _is_resolve_both(h) else "keep" if h["cause"] == "manual" and h["evidence_refs"] is None \
                else ("apply" if h["cause"] == "manual" else h["cause"])
            run = self.runs[h["run_id"]]
            info = self.valid_runs.get(h["run_id"])
            d = self.donations.get(h["donation_id"]) or {}
            if run["command"] != RUN_COMMAND[kind] or (info is not None and not scope_covers(
                    info, run["command"], h["donation_id"], h["streamer_id"], bool(d.get("v2")), h["created_at"])):
                self.add("D-10", "audit_integrity", "history", h["id"], problem="scope_mismatch", run=h["run_id"],
                         donation=h["donation_id"])  # S5-S10: outside the scope, expired, or the wrong command
        for did, ev in self.evals.items():  # an acknowledgement under a run that does not cover its donation
            self.budget.work()  # §2.7.3 checkpoint
            info = self.valid_runs.get(ev["ack_run"]) if ev["ack_run"] is not None else None
            if info is None or not self.in_scope_donation(did):
                continue
            # anchored on the keep's own history row: evaluated_at is refreshed by every later 'acknowledged'
            # evaluation (0034 core upsert), so it would expire a valid keep (an unmatched ack is I12's finding)
            keep = next((h for h in self.budget.each(self.by_donation.get(did, ())) if h["run_id"] == ev["ack_run"]
                         and h["cause"] == "manual" and h["evidence_refs"] is None), None)
            d = self.donations.get(did) or {}
            command = "resolve-both" if keep is not None and _is_resolve_both(keep) else "resolve-keep"
            if keep is not None and (self.runs[ev["ack_run"]]["command"] != command or not scope_covers(
                    info, command, did, d.get("streamer_id"), bool(d.get("v2")), keep["created_at"])):
                self.add("D-10", "audit_integrity", "donation", did, problem="scope_mismatch", run=ev["ack_run"])

    def run_valid_for(self, rid, row, command) -> bool:
        """An I12 exception's run: valid scope, the right command, covering this row's donation at its time."""
        info = self.valid_runs.get(rid)
        if info is None or self.runs[rid]["command"] != command:
            return False
        d = self.donations.get(row["donation_id"]) or {}
        return scope_covers(info, command, row["donation_id"], row["streamer_id"], bool(d.get("v2")),
                            row["created_at"])

    # ── timeline ──
    def periods(self) -> list[tuple]:
        """Active periods [A.created_at, end) from the events in id order (provably commit order), with A's id."""
        out, start, aid = [], None, None
        for e in self.events:
            self.budget.work()  # §2.7.3 checkpoint
            if e["to_state"] == "active" and e["from_state"] != "active":
                start, aid = e["created_at"], e["id"]
            elif e["to_state"] != "active" and e["from_state"] == "active" and start is not None:
                out.append((start, e["created_at"], aid))
                start = None
        if start is not None:
            out.append((start, None, aid))
        return out

    def legacy_timeline(self):
        """Accounting rows that only an active state allows (evaluation, hold, resolved, activation, manual apply),
        timestamped outside every active period by more than the margin: 0034's start-time stamps (CE-1, L-2)
        cannot place them. Reported, never a violation (state gating is enforced inside the database)."""
        periods = self.periods()
        for h in self.history:
            self.budget.work()  # §2.7.3 checkpoint
            if h["cause"] not in ("evaluation", "hold", "resolved", "activation") and not (
                    h["cause"] == "manual" and h["evidence_refs"] is not None):
                continue
            if not self.in_scope_donation(h["donation_id"], h["streamer_id"]):
                continue
            t = h["created_at"]
            if not any(a - MARGIN <= t < ((end + MARGIN) if end else datetime.max.replace(tzinfo=t.tzinfo))
                       for a, end, _ in self.budget.each(periods)):
                self.add("L-2", "legacy_uncertain", "history", h["id"], donation=h["donation_id"])

    # ── I12 / I12-H / I13 per V2 donation ──
    def frozen_value(self, rows, hold) -> int:
        """F(d): the reversal of the last clear (hold_after NULL) row before the current hold began, or 0."""
        accounting_rows = [h for h in self.budget.each(rows) if h["reversed_after_paise"] is not None]
        i = len(accounting_rows)
        while i > 0 and accounting_rows[i - 1]["hold_after"] == hold:
            self.budget.work()  # §2.7.3: a checkpoint per row stepped back over
            i -= 1
        for j in self.budget.each(range(i - 1, -1, -1)):  # the prefix, newest first, without a slice copy
            h = accounting_rows[j]
            if h["hold_after"] is None:
                return _paise(h["reversed_after_paise"])
        return 0

    def row_shape(self, h) -> list[str]:
        """Revision 7 §2.2: what the 0032 / 0034 writers guarantee for each accounting cause."""
        cause, refs, run_id = h["cause"], h["evidence_refs"], h["run_id"]
        clear, same = h["hold_after"] is None, h["reversed_after_paise"] == h["reversed_before_paise"]
        command = (self.runs.get(run_id) or {}).get("command") if run_id is not None else None
        out = []
        if refs is not None:
            each = self.budget.each
            if any(r is None for r in each(refs)):
                out.append("null_ref")
            elif len(set(each(refs))) != len(refs):
                out.append("duplicate_ref")
            elif not all(ref_format_ok(r) for r in each(refs)):
                out.append("ref_format")
        if cause in ("evaluation", "resolved"):
            if not clear:
                out.append("hold_after")
            if (h["hold_before"] is None) != (cause == "evaluation"):
                out.append("hold_before")
            if refs is None:
                out.append("missing_evidence_refs")
            if run_id is not None:
                out.append("run")
        elif cause == "hold":
            if clear:
                out.append("hold_after")
            if refs is not None:
                out.append("hold_refs")
            if not same:
                out.append("amount_changed")
            if run_id is not None:
                out.append("run")
        elif cause == "activation":
            if command != "reconcile":
                out.append("run")
            if clear and refs is None:
                out.append("missing_evidence_refs")
            if not clear and (refs is not None or not same):
                out.append("hold_refs" if refs is not None else "amount_changed")
        elif cause == "manual":
            if not clear:
                out.append("hold_after")
            if refs is not None:
                if command != "resolve-apply":
                    out.append("run")
            elif _is_resolve_both(h):  # 0085: resolve-both may move the amount (I19 checks its bounds)
                if command is None:
                    out.append("run")
                elif command != "resolve-both":
                    out.append("both_run")
            else:  # a keep: the whole keep-operation contract (0034 l. 543-554)
                if command is None:  # §2.2: a missing run is row_shape:run (and D-10's missing_run)
                    out.append("run")
                elif command == "resolve-apply":
                    out.append("apply_refs")
                elif command != "resolve-keep":
                    out.append("keep_run")
                if h["hold_before"] != accounting.DISPUTE_MODE_HOLD:
                    out.append("keep_hold")
                if not same:
                    out.append("amount_changed")
        elif cause == "revert":
            if command != "revert":
                out.append("run")
            if refs is not None:
                out.append("revert_refs")
            if _paise(h["reversed_after_paise"]) != 0 or not clear:
                out.append("revert_shape")
        return out

    def eligible(self, v, d) -> bool:
        """§2.1 step 3: a version the writer could have counted for this donation and its completing payment."""
        payment = d["provider_payment_id"]
        if v["donation_id"] != d["id"] or not payment or v["provider_payment_id"] != payment:
            return False
        if (v["kind"], v["status"]) == ("refund", "processed"):
            return v["amount_paise"] is not None and v["currency"] == d["currency"]
        if (v["kind"], v["status"]) == ("dispute", "lost"):
            return ((v["amount_deducted_paise"] or 0) > 0 and v["phase"] is not None
                    and v["currency"] == "INR" == d["currency"])
        return False

    def i12h(self, d, rows):
        """Revision 7 §2.1, the precedence ladder: row shape, global absence, historical eligibility, chain validity
        and mode impossibility, then the raw-count bounds, then the S2 enumeration. Steps 1-5 never depend on
        enumeration, so a provable defect survives any bound. Exact means consistency, never proof (D5-2)."""
        donation = self.eval_donation(d)
        chain = "valid" if self.chain_valid else "invalid"
        for h in rows:
            self.budget.work()  # §2.7.3 checkpoint
            if h["cause"] not in ACCOUNTING_CAUSES:
                continue
            rules = self.row_shape(h)
            if rules:  # step 1
                self.add("I12-H", "structural", "history", h["id"], donation=d["id"], problem="row_shape:" + rules[0],
                         rules=rules)
                continue
            if h["hold_after"] is not None or h["evidence_refs"] is None:
                continue  # holds, keeps and reverts: shape-checked, nothing to reconstruct
            refs, stored = self.budget.sort(h["evidence_refs"]), _paise(h["reversed_after_paise"])
            raw = {r: self.raw_events(d["id"], r) for r in self.budget.each(refs)}
            detail = {"donation": d["id"], "stored": stored}
            absent = [r for r in self.budget.each(refs) if not raw[r]]
            if absent:  # step 2
                self.add("I12-H", "structural", "history", h["id"], problem="absent_reference", ref=absent[0],
                         **detail)
                continue
            each = self.budget.each  # §2.7.3: one unit per raw version scanned, as the scan runs
            pools = [[{**{f: v[f] for f in ROW_FIELDS}, "conflicting": False} for v in each(raw[r])
                      if self.eligible(v, d)] for r in each(refs)]
            ineligible = [r for r, p in each(zip(refs, pools)) if not p]
            if ineligible:  # step 3
                self.add("I12-H", "structural", "history", h["id"], problem="ineligible_reference",
                         ref=ineligible[0], versions=len(raw[ineligible[0]]), **detail)
                continue
            names_dispute = any(v["kind"] == "dispute" for r in each(refs) for v in each(raw[r]))
            modes = sorted(self.row_modes(names_dispute, self.stripe_mode_of(d)))
            detail["modes_checked"] = modes
            if not modes:  # step 4 on a valid chain: no dispute mode could have written it (Decision B: no downgrade)
                proven = h["cause"] in ("activation", "manual") or h["run_id"] is not None \
                    or accounting.DISPUTE_MODE_HOLD in (h["hold_before"], h["hold_after"])
                self.add("I12-H", "structural", "history", h["id"], problem="unsupported_amount", candidates=[],
                         supporting_modes=[], provenance="0034" if proven else "unproven_0034", **detail)
                continue
            over = next(((r, len(raw[r])) for r in each(refs) if len(raw[r]) > MAX_REF_EVENTS), None)
            combinations = math.prod(len(p) for p in each(pools)) * len(modes)
            if over or combinations > ENUMERATION_BOUND:  # step 5: raw counts, inclusive bounds
                bound = {"bound": "ref_events", "ref": over[0], "events": over[1]} if over \
                    else {"bound": "combinations", "combinations": combinations}
                self.add("I12-H", "historical_ambiguous", "history", h["id"], reason="evidence_cut", basis="evidence",
                         enumeration="over_bound", chain=chain, candidates=[], max_impact_paise=None, **bound,
                         **detail)
                continue
            by_mode = {}
            for m in modes:
                by_mode[m] = set()
                for combo in itertools.product(*pools):
                    self.budget.work()  # §2.7.3 CPU checkpoint
                    rows_ = list(combo)
                    e = accounting.evaluate_in_mode(donation, rows_, m)
                    if e.hold is None and accounting.counted_refs(donation, rows_) == refs:
                        by_mode[m].add(e.reversed_paise)
            supporting = [m for m in modes if stored in by_mode[m]]
            candidates = self.budget.sort(self.budget.collect(*by_mode.values()))  # incremental, one checked sort
            detail["supporting_modes"] = supporting
            impact = max((abs(stored - a) for a in self.budget.each(candidates)), default=None)
            amb = {"enumeration": "complete", "chain": chain, "candidates": candidates, "max_impact_paise": impact}
            if not supporting:  # step 6: no eligible version, under any possible mode, gives it
                self.add("I12-H", "structural", "history", h["id"], problem="unsupported_amount",
                         candidates=candidates, **detail)
            elif supporting != modes or (not self.chain_valid and set(supporting) != set(MODES)):
                # another possible mode gives another outcome; on an invalid I18 chain also any exactness that needs
                # a specific mode (revision 7 §2.1 step 4, H6): only mode-independent conclusions stay definitive
                self.add("I12-H", "historical_ambiguous", "history", h["id"], reason="mode_order", basis="mode",
                         **amb, **detail)
            elif len(candidates) > 1:  # another version of a stored ref gives another amount
                self.add("I12-H", "historical_ambiguous", "history", h["id"], reason="evidence_cut",
                         basis="evidence", **amb, **detail)
            elif not self.nominal(donation, d["id"], h["created_at"], refs, stored, modes):
                # the refs determine the amount, but only an order no prefix within +-M shows explains the row
                self.add("I12-H", "historical_ambiguous", "history", h["id"], reason="evidence_order",
                         basis="evidence", **amb, **detail)

    def nominal(self, donation, did, t, refs, stored, modes) -> bool:
        """S2: a recorded_at prefix within +-M of t reproduces (refs, stored) under every possible mode."""
        states = [[self.outcome_row(r, c)[0] for r in self.cut_rows(did, c)]
                  for c in self.budget.each(self.near_cuts(did, t))]
        return all(any(e.hold is None and e.reversed_paise == stored
                       and accounting.counted_refs(donation, rows_c) == refs
                       for rows_c in self.budget.each(states) for e in [accounting.evaluate_in_mode(donation, rows_c, m)])
                   for m in modes)

    def eval_donation(self, d) -> dict:
        return {"id": d["id"], "provider_payment_id": d["provider_payment_id"], "amount": d["amount"],
                "amount_inr": d["amount_inr"], "currency": d["currency"], "payment_status": d["payment_status"],
                "legacy_source_table": d["legacy_source_table"]}

    def ack_reconstructs(self, did, keep_row, ack_fp) -> tuple[str, dict | None]:
        """A1 (revision 7 §2.4a): never proven on 0034. "forged": no conceivable state under any mode the state ever
        had gives it; "possible": some does; "over_bound" / "replica_failed": the enumeration could not finish."""
        status, out = self.conceivable_fps(
            did, sorted(self.every_mode(self.stripe_mode_of(self.donations.get(did)))))
        if status != "ok":
            return status, out
        return ("possible" if ack_fp in out else "forged"), None

    def origins(self, did, d, ev, fp_now, rows) -> tuple[datetime | None, str]:
        """§4.2 / §5 / §7: the earliest applicable origin and its kind."""
        each = self.budget.each
        events = self.budget.sort([e["recorded_at"] for e in each(self.evidence.get(did, ()))])
        if ev is None:
            return (events[0], "o_ev") if events else (None, "none")
        m_e, f_e = ev["dispute_mode"], ev["evidence_fp"]
        mode_changed = m_e != self.mode_of(d)
        mf, mt = self._mode_keys(self.stripe_mode_of(d))
        evidence_changed = self.fp.get(m_e, {}).get(did) != f_e
        found = []
        if mode_changed:
            # m_e != m_c itself proves a mode change committed after the evaluation; only its time is uncertain when
            # the change's transaction started before the evaluation's (CR-2): never indeterminate for that
            changes = [e["created_at"] for e in each(self.events) if e.get(mf, "hold") != e.get(mt, "hold")]
            later = [t for t in each(changes) if t > ev["evaluated_at"]]
            near = [t for t in each(changes) if t > ev["evaluated_at"] - MARGIN]
            if later:
                found.append((later[0], "o_mode"))
            elif changes:
                found.append((near[0] if near else changes[-1], "o_mode_uncertain"))
        if evidence_changed:
            cands = [t for t in each(events) if t >= ev["evaluated_at"] - MARGIN]
            if cands:
                found.append((cands[0], "o_ev"))
            else:
                caps = [h["created_at"] for h in each(rows) if h["cause"] == "writer" and h["credited_before"] == 0]
                later = [t for t in each(caps) if t > ev["evaluated_at"]]
                near = [t for t in each(caps) if t > ev["evaluated_at"] - MARGIN]  # a capture stamped just before
                if later:
                    found.append((later[0], "o_cap"))
                elif near:
                    found.append((near[0], "o_cap_uncertain"))
        if not found:
            return None, "none"
        return min(found)

    def timing(self, did, t_o, kind) -> tuple[str, dict]:
        """W1-W5 for an origin t_o (0034 data: no proven commit, C-IR2 / C-IR7)."""
        periods = self.periods()
        detail = {"origin": t_o, "origin_kind": kind}
        if kind.endswith("_uncertain"):  # the origin's time is not established (CR-2): attention, never a deadline
            return "boundary_uncertain", detail
        each = self.budget.each
        for a, end, aid in each(periods):
            if a <= t_o and (end is None or t_o < end):
                return active_class(self.c_v - t_o, commit_proven=False), {**detail, "activation_event": aid}
        if any(abs(e["created_at"] - t_o) <= MARGIN for e in each(self.events)
               if (e["from_state"] == "active") != (e["to_state"] == "active")):  # an activation or a freeze
            return "boundary_uncertain", detail
        if self.state != "active":
            return "awaiting_reconciliation", detail
        governing = next(((a, aid) for a, _, aid in each(periods) if a > t_o), None)
        if governing is None:
            return "indeterminate", detail
        a, aid = governing
        return window_class(self.c_v - a, commit_proven=False), {**detail, "activation_event": aid}

    def classify(self):
        """I11 R-DM, I12 agreement and I13 timing for every V2 donation with accounting relevance (§4-§8)."""
        b = self.budget
        relevant = b.collect(self.evals, self.current, self.reversals, self.evidence)
        history_only = {did for did, rows in b.each(self.by_donation.items()) if did not in relevant
                        and any(h["cause"] in ACCOUNTING_CAUSES for h in b.each(rows))}
        for did in b.each(b.sort(b.collect(relevant, history_only))):
            d = self.donations.get(did)
            if d is None or not d["v2"] or not self.in_scope_donation(did):
                continue
            rows = self.by_donation.get(did, [])
            self.i12h(d, rows)
            if did in history_only:  # revision 7 §2.1: I12-H only; nothing current to classify
                continue
            if did in self.violated_donations():  # §4.2 (8): structural / audit classes take precedence
                continue
            self.classify_one(did, d, rows)

    def violated_donations(self) -> set:
        """Every donation with a violation-class finding so far (unchanged definition). Findings are append-only,
        so the index scans only the findings added since its last call (checkpointed); a replaced findings list is
        re-indexed from scratch, so the index is never stale."""
        if getattr(self, "_violations_of", None) is not self.findings or self._violations_seen > len(self.findings):
            self._violations_of, self._violations_seen, self._violated = self.findings, 0, set()
        end = len(self.findings)
        for i in self.budget.each(range(self._violations_seen, end)):  # by index: no copy of the new findings
            f = self.findings[i]
            if SEVERITY[f.cls] == "violation":
                self._violated.add(f.entity_id if f.entity_kind == "donation" else f.detail.get("donation"))
        self._violations_seen = end
        return self._violated  # the index itself (callers test membership only): never copied per call

    def classify_one(self, did, d, rows):
        cur = self.current.get(did, [])
        donation = self.eval_donation(d)
        e = accounting.evaluate_in_mode(donation, cur, self.eval_mode(donation))
        rev = self.reversals.get(did)
        x_applied, x_hold = (rev["applied"], rev["hold"]) if rev else (0, None)
        x_flags = frozenset(self.budget.each(rev["flags"] or ())) if rev else frozenset()
        ev = self.evals.get(did)
        fp_now = self.fp[self.mode_of(d)].get(did)
        detail = {}
        if x_hold is not None:  # F-12: what refunds alone would reverse while held
            refunds = accounting.processed_refunds_paise(donation, cur)
            detail = {"hold": x_hold, "applied_paise": x_applied, "processed_refunds_paise": refunds,
                      "unapplied_refunds_paise": max(0, refunds - x_applied)}
        if ev is not None:  # §7 metadata consistency
            if ev["dispute_mode"] not in ("hold", "apply") or ev["state"] not in ("off", "active", "frozen"):
                self.add("I12", "audit_integrity", "donation", did, problem="evaluation_metadata_altered")
                return
            if fp_now == ev["evidence_fp"] and ev["dispute_mode"] != self.mode_of(d):
                self.add("I12", "audit_integrity", "donation", did, problem="evaluation_metadata_inconsistent")
                return
        if ev is not None and ev["ack_run"] is not None and not any(
                h["run_id"] == ev["ack_run"] and h["cause"] == "manual" and h["evidence_refs"] is None
                for h in self.budget.each(rows)):
            self.add("I12", "audit_integrity", "donation", did, problem="unmatched_ack", run=ev["ack_run"])
            return
        fp_equal = ev is not None and fp_now == ev["evidence_fp"]
        e_flags = e.flags & FLAG_CODES
        last_acct = next((h for h in self.budget.each(reversed(rows)) if h["cause"] in ACCOUNTING_CAUSES), None)

        # R-DM (D-4): a refunds-only hold without a current attributed loss
        if x_hold == accounting.DISPUTE_MODE_HOLD and not accounting.has_lost_dispute(donation, cur):
            if self.state != "active":
                self.add("I11", "awaiting_reconciliation", "donation", did, reason="dispute_mode_hold", **detail)
                return
            if fp_equal:
                self.add("I11", "stale_hold", "donation", did, **detail)
                return

        agree, exception = False, None
        if e.hold is None:
            agree = x_hold is None and x_applied == e.reversed_paise and x_flags == e_flags
        elif x_hold == e.hold:
            agree = x_applied == self.frozen_value(rows, x_hold) and x_flags == e_flags
            if not agree and fp_equal:
                self.add("I12", "structural", "donation", did, problem="frozen_value", applied=x_applied,
                         frozen=self.frozen_value(rows, x_hold))
                return
        elif x_hold is not None and fp_equal:
            self.add("I12", "structural", "donation", did, problem="hold_disagreement", expected=e.hold,
                     stored=x_hold)
            return
        if not agree and x_hold is None and e.hold == accounting.DISPUTE_MODE_HOLD and last_acct is not None \
                and last_acct["cause"] == "manual" and last_acct["evidence_refs"] is None \
                and last_acct["hold_before"] == accounting.DISPUTE_MODE_HOLD and last_acct["hold_after"] is None:
            ok = (self.run_valid_for(last_acct["run_id"], last_acct, "resolve-keep") and ev is not None
                  and ev["ack_run"] == last_acct["run_id"])
            result, bound = self.ack_reconstructs(did, last_acct, ev["ack_fp"]) \
                if ok and ev["ack_fp"] is not None else ("unchecked", None)
            if result == "forged":  # under no mode the state ever had, at no evidence state
                self.add("I12", "audit_integrity", "donation", did, problem="forged_ack", run=last_acct["run_id"])
                return
            if result != "unchecked":  # possibly valid, never proven (A1): no exception; findings are additive only
                if result == "replica_failed":
                    self.add("I10", "structural", "donation", did, problem="fp_replica_mismatch")
                self.add("I12", "historical_ambiguous", "history", last_acct["id"], donation=did,
                         reason="ack_mode_order",
                         basis="mode" if len(self.every_mode(self.stripe_mode_of(d))) > 1 else "evidence",
                         run=last_acct["run_id"], enumeration="complete" if result == "possible" else result,
                         **(bound or {}), **detail)
                if ev["ack_fp"] == fp_now and x_applied == _paise(last_acct["reversed_after_paise"]):
                    # the keep would be the audited exception if its ack were established: a legacy history row
                    # whose authority 0034's timestamps cannot settle (permanent, like I12-H ambiguity)
                    return
                detail["ack"] = "mode_order_uncertain"  # fceadd95 continued here; the later checks still run
            # A1: no other outcome grants the keep exception; an unproven ack never makes the keep agree
        if not agree and x_hold is None and e.hold == BOTH_HOLD and last_acct is not None \
                and _is_resolve_both(last_acct) and last_acct["hold_after"] is None:
            # 0085 (W4 C): the owner's resolve-both on this exact evidence is the audited exception, within I19's
            # bounds [max(R, L), min(captured, R + L)] of the current evidence
            if not (self.run_valid_for(last_acct["run_id"], last_acct, "resolve-both") and ev is not None
                    and ev["ack_run"] == last_acct["run_id"] and ev["ack_fp"] == fp_now and fp_equal):
                self.add("I19", "structural", "donation", did, problem="resolve_both_unauthorised",
                         run=last_acct["run_id"])
                return
            refunds = accounting.processed_refunds_paise(donation, cur)
            lost = accounting.lost_deductions_paise(donation, cur)
            low, high = max(refunds, lost), min(accounting.captured_paise(donation), refunds + lost)
            if x_applied != _paise(last_acct["reversed_after_paise"]) or not low <= x_applied <= high:
                self.add("I19", "structural", "donation", did, problem="resolve_both_bounds", applied=x_applied,
                         low=low, high=high, run=last_acct["run_id"])
                return
            agree, exception = True, "resolve-both"
        if not agree and last_acct is not None and last_acct["cause"] == "revert" and (x_applied, x_hold) == (0, None) \
                and self.run_valid_for(last_acct["run_id"], last_acct, "revert"):
            if self.state != "active":
                agree, exception = True, "revert"
            else:
                self.finish_timing(did, last_acct["created_at"], "o_rev", detail)
                return
        need = ev is None or not fp_equal or not agree
        if not need:
            if exception == "revert" or ev["state"] == "active":  # C-IR5: observed under S, not evaluated_at
                self.add("I13", "processed", "donation", did, **({"exception": exception} if exception else {}))
                return
            self.finish_timing(did, ev["evaluated_at"], "o_ack", detail)  # e.g. a keep while frozen
            return
        if fp_equal and not agree:
            self.add("I12", "structural", "donation", did, problem="evaluation_disagreement",
                     expected=e.reversed_paise, applied=x_applied, hold=x_hold, expected_hold=e.hold)
            return
        t_o, kind = self.origins(did, d, ev, fp_now, rows)
        if t_o is None:
            self.add("I13", "indeterminate", "donation", did, **detail)
            return
        self.finish_timing(did, t_o, kind, detail)

    def finish_timing(self, did, t_o, kind, detail):
        cls, timing = self.timing(did, t_o, kind)
        self.add("I13", cls, "donation", did, **detail, **timing)

    def run(self) -> dict:
        for phase in (self.load, self.i10, self.view_replica, self.per_donation, self.chains, self.runs_check,
                      self.legacy_timeline, self.state_event_chain, self.evidence_attribution, self.refund_snapshots,
                      self.payout_blocks, self.classify):
            self.budget.check()  # §2.7.3: before and after every phase
            phase()
        self.budget.check()
        return self.report()

    def view_replica(self):
        """The verifier's cut replica of 0029's view must equal the view at cut = infinity (no silent drift). From 9159 that
        is payment_provider_current, and payment_integrity_current must equal it with the confirmed outcomes."""
        b = self.budget
        for did in b.each(b.sort(b.collect(self.current, self.evidence))):
            if did not in self.donations or not self.in_scope_donation(did):
                continue
            mine = self.cut_rows(did, "infinity")
            pairs = [("payment_integrity_current", mine, self.current)]
            if self.provider_rows is not None:
                pairs = [("payment_provider_current", mine, self.provider_rows),
                         ("payment_integrity_current", [self.outcome_row(r)[0] for r in b.each(mine)], self.current)]
            for name, rows, stored in pairs:
                view = b.sort(stored.get(did, []), key=lambda r: r["provider_ref"])
                if len(rows) != len(view) or any(dict(x) != dict(y) for x, y in b.each(zip(rows, view))):  # pairwise
                    self.add("I10", "structural", "view", name, problem="view_replica_mismatch", donation=did)

    def report(self) -> dict:
        b = self.budget
        b.check()
        # F8: identity includes the detail, so distinct problems on one entity never collapse; order-independent
        keyed, key_bytes, limit = {}, 0, MAX_BYTES - b.bytes
        for f in b.each(self.findings):
            detail = canonical(f.detail)  # one canonical() call: the accepted single-finding atomic step
            b.check()  # ... checked before the next one
            key_bytes += len(detail)  # the identity strings count against the byte ceiling as they are built
            if key_bytes > limit:
                raise Refused("report byte ceiling exceeded")
            keyed[(f.invariant, f.cls, f.entity_kind, f.entity_id, detail)] = f
        findings = [keyed[k] for k in b.each(b.sort(keyed))]  # one checked sort (§2.7.3)
        counts = defaultdict(int)
        for f in b.each(findings):
            counts[f.cls] += 1
        status = status_of(counts)
        replicas = replica_index(findings, b.each)  # V-A4: one indexed pass, not a scan per A1 finding
        codes = set()
        for f in b.each(findings):
            for code in write_blockers(f, findings, replicas, b.each):  # refuses a malformed finding
                codes.add((code, f.invariant, f.cls, f.entity_kind, f.entity_id))
        blocking = b.sort(codes)
        complete = self.scope_kind == "full"
        g = gates(status, complete, self.state, counts, frozenset(x[0] for x in b.each(blocking)))
        first = self.first
        body = {
            "verifier": VERIFIER_VERSION,
            "database": {"name": first["database"], "head": first["head"],
                         "server_version_num": first["server_version_num"]},
            "snapshot": {"pg_current_snapshot": first["snapshot"], "transaction_timestamp": first["t_v"],
                         "first_statement_clock": first["c_v"]},
            "scope": {"kind": self.scope_kind, "id": self.scope_id, "complete": complete},
            "accounting": {"state": self.state, "dispute_mode": self.mode,
                           **({"stripe_dispute_mode": self.smode} if self.smode is not None else {})},
            "constants": {"margin_seconds": int(MARGIN.total_seconds()), "missed_seconds": int(MISS_AFTER.total_seconds()),
                          "window_seconds": int(WINDOW.total_seconds()), "r_max_ppm": int(R_MAX * 1_000_000)},
            "counts": dict(sorted(counts.items())),
            "findings": [f.as_dict() for f in b.each(findings)],
            "excluded_buckets": b.sort(self.excluded, key=lambda x: x["bucket"]),
            "orphans": {"orphan_buckets": self.orphan_buckets, "orphan_rows": self.orphan_rows},
            "baselines": b.sort(self.baselines, key=lambda x: x["bucket"]),
            "limitations": list(LIMITATIONS),
            "not_attested": list(NOT_ATTESTED),
            "administrators": {"allow_list_sha256": self.admin_list_sha256, "approved": b.sort(self.admins)},
            # work_units: everything done up to here; the report's own size check and serialization (below)
            # are enforced against the same ceiling and deadline but cannot be included in the report itself
            "runtime": {"rows_loaded": b.rows, "bytes_loaded": b.bytes, "work_units": b.units,
                        "work_units_scope": "excludes the report's own serialization",
                        "provisional_ceilings": {"statement_cap_ms": STATEMENT_CAP_MS, "fetch_batch": FETCH_BATCH,
                                                 "max_rows": MAX_ROWS, "max_bytes": MAX_BYTES, "max_work": MAX_WORK}},
            "write_blockers": [{"blocker": b, "invariant": i, "class": c, "entity_kind": k, "entity_id": e}
                               for b, i, c, k, e in self.budget.each(blocking)],
            "gates": g,
            "status": status,
            "exit_code": EXIT_CODES[status],
        }
        # §2.7.3: the byte ceiling includes the canonical report; the retained report is bounded first (cheap, stops
        # at the limit), then its exact canonical size is streamed; both refuse before anything is serialized
        limit = MAX_BYTES - b.bytes
        if _value_bytes(body, limit, b) > limit:
            raise Refused("report byte ceiling exceeded")
        _, body["digest"] = canonical_stream(body, limit, b)  # == finish(body)["digest"], in one checked stream
        b.check()
        return body


def _guard(first: dict):
    if first["session_user"] != READONLY_ROLE or first["current_user"] != READONLY_ROLE:
        raise Refused("verify runs as hyperchat_readonly only (session and current user)")
    if first["isolation"] != "repeatable read":
        raise Refused("verify needs one REPEATABLE READ snapshot")
    if first["read_only"] != "on":
        raise Refused("verify needs a READ ONLY transaction")
    if first["server_version_num"] < MIN_SERVER:
        raise Refused("PostgreSQL 15 or later required")
    if first["head"] not in EXPECTED_HEADS:
        raise Refused(f"database head {first['head']!r}, expected one of {', '.join(EXPECTED_HEADS)} (6a-2 verifies "
                      "0034 data, on a registered head's schema)")


def scope_args(creator: str | None, donation: str | None) -> tuple[str, str | None]:
    """F7: identity tests, never truthiness; an explicit empty, blank or malformed id refuses (no widening)."""
    if creator is not None and donation is not None:
        raise Refused("--creator and --donation are exclusive")
    kind, sid = ("creator", creator) if creator is not None else (
        ("donation", donation) if donation is not None else ("full", None))
    if sid is not None:
        try:
            sid = str(uuid.UUID(sid))
        except (ValueError, TypeError, AttributeError):
            raise Refused("scope id is not a uuid") from None
    return kind, sid


def _db_reason(exc: Exception) -> str:
    if isinstance(exc, psycopg.errors.QueryCanceled):
        return "statement timeout or cancellation (deadline)"
    if isinstance(exc, psycopg.errors.LockNotAvailable):
        return "lock timeout"
    if isinstance(exc, psycopg.errors.InsufficientPrivilege) and "row-level security" in str(exc):
        return "row_security: read_filtered"  # §5.6: a policy appeared after the catalog check
    return f"database error: {type(exc).__name__}"


def _close(conn):
    try:
        conn.close()
    except Exception:  # noqa: BLE001 - cleanup never masks the result
        pass


def _release(conn, session: Session) -> bool:
    """§2.7.1 steps 2-3: ROLLBACK (close the connection if it fails), then confirm IDLE or closed. Cleanup always
    runs, whatever time remains."""
    try:
        session.protocol("ROLLBACK")
    except Exception:  # noqa: BLE001
        _close(conn)
    try:
        session.cur.close()
    except Exception:  # noqa: BLE001
        pass
    if getattr(conn, "closed", False):
        return True
    try:
        idle = conn.info.transaction_status == TransactionStatus.IDLE
    except Exception:  # noqa: BLE001
        idle = False
    if not idle:
        _close(conn)
    return idle


def verify(conn: psycopg.Connection, *, creator: str | None = None, donation: str | None = None,
           max_seconds: float | None = None, clock=time.monotonic, admins=frozenset(),
           admin_list_sha256: str | None = None) -> dict:
    """Run the verifier on `conn` (autocommit, hyperchat_readonly) within `max_seconds` (required: no production
    default). The report is built, the snapshot released and the release confirmed, and only then is the deadline
    checked: no success is returned after it (§2.7.1). Never raises for a verification problem."""
    try:
        scope_kind, scope_id = scope_args(creator, donation)
    except Refused as exc:
        both = creator is not None and donation is not None
        return refused_report(str(exc), {} if both else {"kind": "creator" if creator is not None else "donation"})
    scope = {"kind": scope_kind, "id": scope_id, "complete": scope_kind == "full"}
    try:
        budget = Budget(max_seconds, clock)
    except Refused as exc:
        return refused_report(str(exc), scope)
    if not conn.autocommit:
        return refused_report("verify needs an autocommit connection (it opens its own transaction)", scope)
    report = reason = None
    session = Session(conn.cursor(row_factory=dict_row), budget)
    try:
        session.protocol("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        # NV6-4: no inherited search_path; public objects resolve only as public.x (no shadowed built-in or operator)
        session.protocol("SET LOCAL search_path = pg_catalog, pg_temp")
        session.protocol("SET LOCAL lock_timeout = '5s'")
        session.protocol("SET LOCAL row_security = off")  # §5.6: a filtered read errors instead
        first = _select(session, FIRST)[0]  # the transaction's snapshot is taken here
        _guard(first)
        report = Verifier(session, first, scope_kind, scope_id, budget=budget, admins=admins,
                          admin_list_sha256=admin_list_sha256).run()
    except Refused as exc:
        reason = str(exc)
    except psycopg.Error as exc:
        reason = _db_reason(exc)
    finally:
        released = _release(conn, session)
    if not released:
        return refused_report("the snapshot release could not be confirmed (connection closed)", scope)
    if reason is not None:
        return refused_report(reason, scope)
    if budget.expired():
        return refused_report("deadline exceeded (checked after the snapshot release)", scope)
    return report


# §2.7.2: the approved data statements (exact module constants); each is read through a bounded cursor
_APPROVED_SQL = frozenset({
    FIRST, DONATIONS, STREAMERS, TOTALS, HISTORY, REVERSALS, CURRENT, PROVIDER_CURRENT, CASE_REPORTS, EVIDENCE, ALL_EVENTS,
    EVALUATIONS, STATE, EVENTS,
    STRIPE_SNAPSHOTS, BLOCKS_VIEW, ALERT_GAPS, ADOPTION_GAPS, RECONCILER_FINDINGS, RECONCILER_LAST_SEEN,
    RUNS, CUT_ROWS, REF_EVENTS, FP_SETS, EVIDENCE_CUTS, FP_CUT, FP_NOW, CAT_ROLES, CAT_MEMBERS_16, CAT_MEMBERS_15,
    CAT_DATABASE, CAT_RELATIONS, CAT_SCHEMA, CAT_TABLE_RIGHTS, CAT_TABLE_RIGHTS_17, CAT_COLUMN_RIGHTS, CAT_FUNCTION_RIGHTS,
    CAT_SCHEMA_CREATE, CAT_FUNCTION_ACL, CAT_SCHEMA_ACL, CAT_TABLE_ACL, CAT_COLUMN_ACL, CAT_TRIGGERS, CAT_RULES,
    CAT_FUNCTIONS, CAT_HOLDINGS, *WITH_OWNER.values(),
})


def data_queries_naming(rels) -> list:
    """The relations of `rels` that an approved statement names (N7: a data False relation is never one)."""
    return sorted({r for r in rels for q in _APPROVED_SQL if re.search(rf"\b{re.escape(r)}\b", q)})


assert not data_queries_naming(all_heads().no_data)  # the verifier (as readonly) never reads a catalog-only relation
