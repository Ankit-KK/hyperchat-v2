"""Final exchange rate for both shares: the creator's and the platform's INR follow the evidenced rate (Q-10, plan 7.6).

Revision ID: 0122 (reserved by the owner 2026-12-20)
Revises: 0121

0098 records the evidenced settlement rate of a non-INR donation and the whole difference as one `fx` memo entry; the
shares stayed at the provisional rate. This migration moves them, by ADDED entries only:

* entry kind fx_final_share (components gross, creator, tds, platform, and commission when one was accrued): the signed
  INR difference between the share as booked and the share at the final rate, at the fee snapshot stored with the
  donation. amount_minor is 0 (the paid currency never changes). It splits what 0098's `fx` memo already states and is
  never added to that memo. A slice that does not move has no entry.
* ledger_fx_share_settlements: one append-only record per donation, the ONLY marker that the shares are final (a zero
  difference and a fully refunded donation have no entries).
* ledger_fx_shares_settle(donation) and its walker: settle through 0098, then settle on what is left after refunds.
  It waits (held, reversal_pending) while PAY-15 holds the donation or the ledger has not mirrored a refund.
* Both posters (0067, 0083) reverse a refund that comes after it on the final INR, so a full refund ends at zero.
  ledger_reversal_state (0072), the commission poster (0073) and the margin view (0081) read the final shares.
* ledger_fx_refund_settle(donation) (Q-133): the shares are reversed pro rata on the final INR; what the provider really
  took for the refunds is its settlement lines (matched by refund id). The difference is HyperChat's own entry, kind
  fx_refund_difference (component fx, never a creator, platform or agency share), with a record of its evidence in
  ledger_fx_refund_settlements. Without a settled INR line for EVERY processed refund the answer is missing_evidence and
  nothing is written: missing is never zero.
* Commission (Q-134): the donation's recorded rate on the final gross, both ways, never above the platform share nor
  agency_commission_policy's ceiling (commission_bp keeps the rate used, so later refunds reverse at the same one).
  0073's CHECK applied_bp = min(rate, fee) becomes its upper bound, for an accrual the ceiling caps. Without a recorded ceiling the shares of a donation with a commission do not become final.
* Payouts (Q-135): ledger_payout_figures withholds the foreign donation whose shares are not final. The WHOLE account is
  held (creator-scope row fx_unreconciled of payout_blocks_in_force, which the batch close, approval, manifest, export and
  re-delivery all read) while a foreign donation cannot be trusted (ledger_fx_account_holds): its settlement evidence
  disagrees with itself or with the record, comes twice, is gone, or once contradicted itself and is not verified since
  (ledger_fx_evidence_state), or its booked shares are not the
  approved rule on what is left. Both are read from the evidence and the ledger as they are at that moment, never from a
  marker some job must have written first; the evidence tables join 0097's payout fence. 0090's blanket exclusion of every
  creator with a foreign donation ends; the line reason fx_unreconciled now means that account hold. The shadow build
  (0075) raises its critical alert for PAY-15 holds only, not for a donation that waits for its settlement.
* An INR donation paid through STRIPE follows the same rules (Q-115): Stripe pays it out converted, so its INR is not
  final either. It is withheld and reconciled like a foreign donation, ledger_fx_unsettled (0098) lists it, and
  ledger_fx_settle answers awaiting_settlement_record. No evidence of a Stripe settlement exists yet, foreign or INR
  (0098's own CHECKs refuse the record), so none of them can become final before the migration that brings it.
* The administrators' entry list (0093) accepts the new kind as a filter.
* The three administrator reads replaced here (summary, entry list, import preview) also need a live session of the
  administrator they name: not revoked, neither idle nor absolute expiry reached by the clock, not by the start of the
  transaction. admin_session_present(actor) answers that, and is VOLATILE because the reads are STABLE: a STABLE function
  sees the database as it was when its statement began or its cursor was declared. Their refusal is the one they had;
  above READ COMMITTED, where a session ended meanwhile would not be seen, they are an error. This change does not
  claim complete protection against concurrent changes; the documented limits are in the internal design record.
* Which evidence counts (Q-115: "If settlement evidence is missing, incomplete or inconsistent, the affected donation
  remains unsettled."). ledger_settlement_confirmed(settlement): the provider's newest status says it was sent (processed
  / paid), the sync's newest stored read covers every stored line (an imported file alone settles nothing), and no report of
  it contradicts its lines (total_mismatch at the current sum, currency_mismatch, line_conflict). Once reported, such a
  contradiction stays until the lines change: the provider's later agreement is stored nowhere, so it stays closed.
  0094's rematch and import preview class every other line of a CONVERTED donation (foreign, or paid through Stripe)
  `pending`; 0094's ready answers false for an unknown hold. A rupee donation through Razorpay keeps 0094's classes
  exactly (owner 2026-12-23: "Preserve [...] all existing Razorpay INR behaviour"): its INR is final when it is paid, and
  no money decision reads its class. ledger_fx_settlement_usable adds the owner's bank receipts: at least one that
  counts now, together exactly the settlement's net in its currency, EVERY one verified (owner 2026-12-23), added up at
  every read and never taken from 0094's stored comparison. A receipt the settlement ever had must have ended in a
  verified one: an entry of zero is typed in, not bank evidence (owner 2026-12-24), so it settles nothing. The recorded limit (max_rate_change_bp of the switch row, newest one given) bounds the final rate and the cost of a refund
  around the donation's recorded rate; without a recorded limit nothing is settled (awaiting_limit). The FX readers ask at
  every read, before 0098's permanent record is written; evidence that stops counting later holds the account at once, and
  the walker alerts it daily (evidence_withdrawn) and undoes nothing.
* One donation in two settlements (owner 2026-12-23): refused, alerted and the account held, also when both state the same
  amount (refused_duplicate_evidence; 0098 counted such lines as one). It counts as soon as the provider confirms both
  settlements, before any bank receipt. The same settlement read again is the same line and changes nothing. Nothing here
  corrects or sets aside a line.
* A contradiction ends with verified evidence only (owner 2026-12-24). A settlement the provider later reports as failed,
  puts on hold or contradicts no longer counts, but the donation stays `unresolved` and the account held until exactly one
  line is left in a confirmed settlement, its bank receipt is verified, and the settlement that dropped out has no open
  exposure: the provider calls it failed, and every bank receipt it ever had (by reference or UTR, in any case) was corrected to a
  verified one that names another settlement. An entry of zero does not do that. No receipt can be verified yet, so no such
  hold ends under this migration. It is read from the matches, which are never changed;
  two settlements that never counted at the same time (one failed, then the next one came) are no contradiction, unless the
  earlier one was ever named by a bank receipt: then two settlements claim the money, in whichever order they came. Matches
  from before this migration count as they were classed then, so an account can be held from its installation on.
* The critical alert of an evidence hold is written by ledger_settlement_rematch, which every import, every sync that
  reads a settlement (0099's function, replaced here: also when it stores no batch) and every recorded receipt or
  correction (0094's, replaced here) ends with, in the same transaction, with the switch off too. The same evidence is
  alerted once a day at most; new evidence is another incident and is alerted at once. The walkers repeat it daily while
  they run (`unresolved` is repeated by the next change only). Not a second alert channel: the kind, the reasons and the once-a-day rule are 0098's.
* ledger_settlement_receipt_verified(receipt) answers NO for every receipt, so after this migration alone no converted
  donation becomes final. No table, setting or grant changes that answer. The migration that brings what the owner requires
  of a verification (stored private evidence, its reference and fingerprint, a passkey approval bound to the facts, a
  permanent record) replaces its text; the tables it then reads must join 0097's payout fence.

Activation: ledger_fx_shares_switch, 0096's pattern (owner-only writer, append-only, no row = off, no row is inserted).
hyperchat_ledger_poster may execute the gated walker only, which returns {"disabled": 0} while the switch is off; while on
it runs 0098's walker and then this one. No program calls it yet. Every other function is the owner's. Until then every
foreign donation stays withheld. Existing settlement records are not touched here: the same walker gives them their shares.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0122"
down_revision = "0121"
branch_labels = None
depends_on = None

_HERE = pathlib.Path(__file__).parent


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, (sql.count(old), old)
    return sql.replace(old, new)


def _replace_fn(sql: str) -> str:
    return sql if "CREATE OR REPLACE FUNCTION " in sql else _once(sql, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")


_LEDGER = _load(_HERE / "0067_ledger_foundation.py")
_SEAMS = _load(_HERE / "0072_ledger_reversal_seams.py")
_COMMISSION = _load(_HERE / "0073_agency_commission_accrual.py")
_FIGURES = _load(_HERE / "0075_ledger_payout_shadow.py")
_MARGINS = _load(_HERE / "0081_agency_margins.py")
_READS = _load(_HERE / "0093_ledger_admin_reads.py")
_STRIPE = _load(_HERE / "0083_ledger_stripe_postings.py")
_EXPORT = _load(_HERE / "0097_ledger_payout_export.py")
_BLOCKS = _load(_HERE / "0084_reversal_alerts_payout_blocks.py")
_SETTLE = _load(_HERE / "0098_ledger_fx_settlements.py")
_RECORDS = _load(_HERE / "0094_ledger_settlement_records.py")
_SYNC = _load(_HERE / "0099_settlement_sync.py")
_SWITCH = _load(_HERE / "0096_ledger_stripe_posting_switch.py")
_SUMMARY = _load(_HERE / "0100_ledger_payout_block_reasons.py")
_ROLES = _load(_HERE.parent / "runtime_roles.py")

LOCK_SPACE = _LEDGER.LOCK_SPACE  # the ledger's per-donation advisory lock
EVERYONE = _ROLES.everyone()
KIND = "fx_final_share"
SHARES = "public.ledger_fx_share_settlements"
REFUND_KIND, REFUNDS = "fx_refund_difference", "public.ledger_fx_refund_settlements"
SWITCH = "public.ledger_fx_shares_switch"
TABLES = (SHARES, REFUNDS, SWITCH)
# what the payout figures and blocks read from here on (0097's fence)
FENCED = (SHARES, "public.ledger_fx_settlements", "public.ledger_settlement_lines", "public.ledger_settlement_matches",
          "public.ledger_settlement_batches", "public.ledger_settlements", "public.ledger_settlement_states",
          "public.ledger_settlement_line_states",
          "public.ledger_settlement_discrepancies", "public.ledger_settlement_receipts")
APPLY = "public.ledger_fx_shares_settle(uuid)"
PENDING = "public.ledger_fx_shares_settle_pending(integer)"
REFUND = "public.ledger_fx_refund_settle(uuid)"
HOLDS = "public.ledger_fx_account_holds(uuid)"
EVIDENCE = "public.ledger_fx_evidence_state(uuid)"
SETTER = "public.ledger_set_fx_shares(boolean, integer, text, text, text)"
CONFIRMED = "public.ledger_settlement_confirmed(bigint)"
VERIFIED = "public.ledger_settlement_receipt_verified(bigint)"
USABLE = "public.ledger_fx_settlement_usable(bigint)"
LINE_USABLE = "public.ledger_fx_line_usable(bigint)"
RATE_STATE = "public.ledger_fx_rate_state(bigint, bigint)"
RULES = (CONFIRMED, VERIFIED, USABLE, LINE_USABLE, RATE_STATE)
GATED = "public.ledger_fx_shares_pending_gated(integer)"
# the donations whose INR is final only with settlement evidence: every foreign one, and every one through Stripe (Q-115)
CONVERTED = "({0}.currency <> 'INR' OR {0}.provider = 'stripe')"
POSTER = "hyperchat_ledger_poster"

TABLE_SQL = (f"""
    CREATE TABLE {SHARES} (
        donation_id uuid PRIMARY KEY,  -- no FK, as ledger_entries; one final settlement per donation
        streamer_id uuid NOT NULL,
        settlement_id bigint NOT NULL UNIQUE REFERENCES public.ledger_fx_settlements (id),
        final_gross_inr_paise bigint NOT NULL CHECK (final_gross_inr_paise > 0),  -- before any refund
        reversed_minor bigint NOT NULL CHECK (reversed_minor >= 0),  -- refunded when the shares were settled
        gross_change_paise bigint NOT NULL,
        creator_change_paise bigint NOT NULL,
        tds_change_paise bigint NOT NULL,
        platform_change_paise bigint NOT NULL,
        commission_change_paise bigint NOT NULL,  -- inside the platform share, 0 without an accrual
        commission_bp integer CHECK (commission_bp BETWEEN 0 AND 10000),  -- the capped rate used; NULL: no accrual yet
        settled_at timestamptz NOT NULL DEFAULT now(),
        CHECK (gross_change_paise = creator_change_paise + tds_change_paise + platform_change_paise)
    )
""", f"""
    CREATE TABLE {REFUNDS} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        donation_id uuid NOT NULL REFERENCES {SHARES} (donation_id),
        refunded_minor bigint NOT NULL CHECK (refunded_minor > 0),            -- all processed refunds so far
        reversed_inr_paise bigint NOT NULL CHECK (reversed_inr_paise >= 0),   -- them, pro rata on the final gross
        refund_inr_paise bigint NOT NULL CHECK (refund_inr_paise > 0),        -- what the provider took for them
        difference_paise bigint NOT NULL,                                     -- so far; negative: HyperChat paid more
        change_paise bigint NOT NULL,                                         -- what this step added (its entry, if any)
        evidence_line_ids bigint[] NOT NULL CHECK (cardinality(evidence_line_ids) > 0),
        recorded_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (donation_id, refunded_minor),
        CHECK (difference_paise = reversed_inr_paise - refund_inr_paise)
    )
""", _once(_once(_SWITCH.TABLE_SQL, _SWITCH.TABLE, SWITCH), "        enabled boolean NOT NULL,\n", """\
        enabled boolean NOT NULL,
        -- the furthest a final rate may be from the donation's recorded rate; NULL keeps the newest one given
        max_rate_change_bp integer CHECK (max_rate_change_bp BETWEEN 1 AND 10000),
        CHECK (NOT enabled OR max_rate_change_bp IS NOT NULL),
"""))

# (constraint, definition after): the definition before is 0083's, cut from its own list
_BEFORE = {name: after for name, _, after in _STRIPE.CHECKS}
CHECKS = (
    ("ledger_entries_entry_kind_check", _once(_BEFORE["ledger_entries_entry_kind_check"], f"'{_STRIPE.FX_KIND}')",
                                              f"'{_STRIPE.FX_KIND}', '{KIND}', '{REFUND_KIND}')")),
    ("ledger_entries_kind_component", _BEFORE["ledger_entries_kind_component"]
     + f" OR (entry_kind = '{KIND}' AND component <> 'fx') OR (entry_kind = '{REFUND_KIND}' AND component = 'fx')"),
    ("ledger_entries_recognition", _once(_BEFORE["ledger_entries_recognition"], f"'{_STRIPE.FX_KIND}')",
                                         f"'{_STRIPE.FX_KIND}', '{KIND}', '{REFUND_KIND}')")),
    # a signed, non-zero INR difference keyed by its own record's id, as 0098's memo entry
    ("ledger_entries_fx_final_share", f"entry_kind NOT IN ('{KIND}', '{REFUND_KIND}') OR (amount_minor = 0 AND "
                                      "amount_inr_paise <> 0 AND source_version > 0 AND reversed_target_minor IS NULL)"),
)

# an accrual after the final rate may be capped by the ceiling too (Q-134): 0073's equality becomes its upper bound, and
# the row keeps the recorded rate, the fee and the rate used side by side
ACCRUAL_CHECK = "public.agency_commission_accruals", "agency_commission_accruals_check"
_APPLIED = "applied_bp {} LEAST(rate_bp, fee_bp)"


def _accrual_check(op_sql: str) -> None:
    table, name = ACCRUAL_CHECK
    op.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}, ADD CONSTRAINT {name} CHECK ({op_sql})")


# ── the posters: a refund after the final rate reverses the FINAL shares ─────────
# With a share settlement, the figures the rest of the body works on are restated once: the original allocation is the
# rule at the final gross, and `c` (reversed so far) is that allocation minus what the ledger now holds. Everything
# below then posts the difference to the rule on what remains, unchanged. Without a settlement nothing differs.
def _final_reversal(sql: str) -> str:
    sql = _once(sql, "        v_out text := 'unchanged';\n",
                "        v_out text := 'unchanged';\n        v_final bigint;\n        moved record;\n")
    return _once(sql, "        v_rc := v_c - public.ledger_rule_creator(s.amount_minor - v_r, s.fee_bp, s.tds_bp);\n", f"""\
        SELECT f.final_gross_inr_paise INTO v_final FROM {SHARES} f WHERE f.donation_id = d.id;
        IF FOUND THEN
            SELECT COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'gross'), 0) AS g,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'creator'), 0) AS c,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'tds'), 0) AS t
                INTO moved FROM public.ledger_entries l WHERE l.donation_id = d.id AND l.entry_kind = '{KIND}';
            c.gi := c.gi - moved.g + v_final - s.amount_inr_paise;
            c.ci := c.ci - moved.c + public.ledger_rule_creator(v_final, s.fee_bp, s.tds_bp) - v_ci;
            c.ti := c.ti - moved.t + public.ledger_rule_tds(v_final, s.tds_bp) - v_ti;
            c.pi := c.gi - c.ci - c.ti;  -- the platform is the remainder, before and after
            v_ci := public.ledger_rule_creator(v_final, s.fee_bp, s.tds_bp);
            v_ti := public.ledger_rule_tds(v_final, s.tds_bp);
            s.amount_inr_paise := v_final;
            v_ri := div(v_final::numeric * v_r, s.amount_minor)::bigint;
        END IF;
        v_rc := v_c - public.ledger_rule_creator(s.amount_minor - v_r, s.fee_bp, s.tds_bp);
""")


POST_SQL = _final_reversal(_replace_fn(_LEDGER.POST_SQL))
POST_STRIPE_SQL = _final_reversal(_replace_fn(_STRIPE.POST_SQL))

# ── 0072's seam: the version is a REFUND's (a settlement id would hide the next refund from the commission poster) ──
STATE_SQL = _once(_replace_fn(_SEAMS.STATE_SQL), "SELECT max(l.source_version),",
                  "SELECT COALESCE(max(l.source_version) FILTER (WHERE l.entry_kind = 'component_reversal'), 0),")
for _kind, _component in (("gross_recognized", "gross"), ("platform_allocation", "platform")):
    STATE_SQL = _once(STATE_SQL, f"sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = '{_kind}')",
                      f"sum(l.amount_inr_paise) FILTER (WHERE l.component = '{_component}'\n"
                      f"                                                            AND l.entry_kind IN ('{_kind}', '{KIND}'))")

# ── 0073: what the settlement already moved counts as posted, so a later step only posts the rest ────────────────
COMMISSION_SQL = _once(_replace_fn(_COMMISSION.POST_SQL), """\
        SELECT max(l.source_version) FILTER (WHERE l.component = 'commission') AS kv,
""", """\
        SELECT max(l.source_version) FILTER (WHERE l.component = 'commission'
                                             AND l.entry_kind = 'component_reversal') AS kv,
""")
COMMISSION_SQL = _once(COMMISSION_SQL, """\
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'commission'), 0)::bigint AS rki
            INTO r FROM public.ledger_entries l
            WHERE l.donation_id = p_donation AND l.entry_kind = 'component_reversal';
""", f"""\
               COALESCE(sum(CASE l.entry_kind WHEN '{KIND}' THEN -l.amount_inr_paise ELSE l.amount_inr_paise END)
                        FILTER (WHERE l.component = 'commission'), 0)::bigint AS rki
            INTO r FROM public.ledger_entries l
            WHERE l.donation_id = p_donation AND l.entry_kind IN ('component_reversal', '{KIND}');
""")

# the ceiling (Q-134): an accrual after the final rate is capped by it, a reversal uses the capped rate already used
COMMISSION_SQL = _once(COMMISSION_SQL, """\
            v_applied := LEAST(a.rate_bp, s.fee_bp);  -- OD-P8-3 (a): clamped to the SNAPSHOTTED fee
""", f"""\
            v_applied := LEAST(a.rate_bp, s.fee_bp);  -- OD-P8-3 (a): clamped to the SNAPSHOTTED fee
            IF EXISTS (SELECT 1 FROM {SHARES} f WHERE f.donation_id = p_donation) THEN
                v_applied := (SELECT LEAST(v_applied, y.ceiling_bp) FROM public.agency_commission_policy y
                              WHERE y.ceiling_bp IS NOT NULL);
                IF v_applied IS NULL THEN
                    RETURN 'no_ceiling';  -- fail closed: no recorded ceiling, no commission on the final value
                END IF;
            END IF;
""")
COMMISSION_SQL = _once(COMMISSION_SQL, """\
        v_tk := c.k - LEAST(""", f"""\
        c.bp := LEAST(c.bp, (SELECT f.commission_bp FROM {SHARES} f WHERE f.donation_id = p_donation));  -- NULL: ignored
        v_tk := c.k - LEAST(""")

# ── 0081's INR columns: net of the final shares; the cost base is the settled gross (recognition plus 0098's memo) ──
MARGIN_SQL = _replace_fn(_MARGINS.MARGIN_VIEW_SQL)
for _kind, _component in (("gross_recognized", "gross"), ("platform_allocation", "platform")):
    MARGIN_SQL = _once(MARGIN_SQL, f"sum(CASE WHEN l.entry_kind = '{_kind}' THEN l.amount_inr_paise\n",
                       f"sum(CASE WHEN l.entry_kind = '{_kind}' THEN l.amount_inr_paise\n"
                       f"                                         WHEN l.entry_kind = '{KIND}' AND l.component = '{_component}'\n"
                       "                                         THEN l.amount_inr_paise\n")
MARGIN_SQL = _once(MARGIN_SQL, "sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'gross_recognized'),",
                   "sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind IN ('gross_recognized',\n"
                   f"                                                                               '{_STRIPE.FX_KIND}')),")
MARGIN_SQL = _once(MARGIN_SQL, """\
                       COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                                AND l.component = 'commission'), 0)::bigint AS kri
""", f"""\
                       COALESCE(sum(CASE l.entry_kind WHEN '{KIND}' THEN -l.amount_inr_paise ELSE l.amount_inr_paise END)
                                FILTER (WHERE l.entry_kind IN ('component_reversal', '{KIND}')
                                        AND l.component = 'commission'), 0)::bigint AS kri
""")

# ── which settlement evidence counts (Q-115) ─────────────────────────────────────
# shortcut: each call adds up the settlement's lines and looks through its batches; index the batch label if they grow
CONFIRMED_SQL = """
    CREATE FUNCTION public.ledger_settlement_confirmed(p_settlement bigint) RETURNS boolean
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT COALESCE((
            SELECT (SELECT t.status = CASE s.provider WHEN 'razorpay' THEN 'processed' WHEN 'stripe' THEN 'paid' END
                    FROM public.ledger_settlement_states t WHERE t.settlement_id = s.id AND t.status IS NOT NULL
                    ORDER BY t.id DESC LIMIT 1)
               -- the sync stores a settlement whole, so equal counts are the same lines: none came from a file alone
               AND n.lines = (SELECT b.row_count FROM public.ledger_settlement_batches b
                              WHERE b.source = s.provider || '_api' AND b.label = 'api:' || s.provider_ref
                              ORDER BY b.id DESC LIMIT 1)
               AND NOT EXISTS (SELECT 1 FROM public.ledger_settlement_discrepancies q
                               WHERE q.provider = s.provider AND q.settlement_ref = s.provider_ref
                                 AND (q.code IN ('currency_mismatch', 'line_conflict')
                                      OR (q.code = 'total_mismatch' AND q.computed_minor = n.net)))
            FROM public.ledger_settlements s
            CROSS JOIN LATERAL (SELECT count(*) AS lines, sum(l.net_minor) AS net FROM public.ledger_settlement_lines l
                                WHERE l.settlement_id = s.id) n
            WHERE s.id = p_settlement), false)
    $$
"""

VERIFIED_SQL = """
    CREATE FUNCTION public.ledger_settlement_receipt_verified(p_receipt bigint) RETURNS boolean
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        -- NO for every receipt, until the migration that meets the owner's six requirements of 2026-12-23 replaces this
        -- text: private stored evidence, its reference and fingerprint, a single-use passkey approval of exactly these
        -- facts, refusal of missing or contradictory evidence, a permanent record, no silent replacement.
        SELECT false
    $$
"""

def _names(receipt: str) -> str:
    """`receipt` names settlement s, by its reference or its UTR. Both are typed in: compared whatever their case. What
    is added up as the money received (ledger_fx_settlement_usable) must also name it exactly."""
    return (f"(upper({receipt}.settlement_ref) = upper(s.provider_ref) OR upper({receipt}.reference) IN (\n"
            "                          SELECT upper(u.utr) FROM public.ledger_settlement_states u WHERE u.settlement_id = s.id))")


def _open_receipt(or_names: str = "") -> str:
    """Of settlement s: a bank receipt it ever had, by its reference or its UTR, whose newest correction is no verified
    receipt. An entry of zero is typed in and proves nothing (owner 2026-12-24), so it is never one.
    shortcut: reads every receipt of the provider per settlement; index the bank reference if they grow."""
    return f"""EXISTS (
                WITH RECURSIVE chain (id, amount_minor, settlement_ref, reference) AS (
                    SELECT c.id, c.amount_minor, c.settlement_ref, c.reference FROM public.ledger_settlement_receipts c
                    WHERE c.provider = s.provider AND c.amount_minor > 0
                      AND {_names("c")}
                    UNION ALL
                    SELECT x.id, x.amount_minor, x.settlement_ref, x.reference
                    FROM public.ledger_settlement_receipts x JOIN chain ON x.supersedes_id = chain.id)
                SELECT 1 FROM chain z
                WHERE NOT EXISTS (SELECT 1 FROM public.ledger_settlement_receipts x WHERE x.supersedes_id = z.id)
                  AND (z.amount_minor = 0 OR {VERIFIED.replace("(bigint)", "(z.id)")} IS NOT TRUE{or_names}))"""


# confirmed, and the bank receipts that count now (the owner's; no runtime role writes one) are of exactly its net, in its
# currency, and each one verified. Added up at every read, by 0094's rule for `matched`; its stored class is for review only
USABLE_SQL = f"""
    CREATE FUNCTION public.ledger_fx_settlement_usable(p_settlement bigint) RETURNS boolean
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT {CONFIRMED.replace("(bigint)", "(p_settlement)")} AND COALESCE((
            SELECT r.total = n.net AND r.verified  -- no receipt: no total, so no
                   AND n.lowest = n.highest AND r.lowest = n.lowest AND r.highest = n.lowest  -- one currency, the same
                   AND NOT {_open_receipt()}
            FROM public.ledger_settlements s
            CROSS JOIN LATERAL (SELECT sum(l.net_minor) AS net, min(l.currency::text) AS lowest,
                                       max(l.currency::text) AS highest
                                FROM public.ledger_settlement_lines l WHERE l.settlement_id = s.id) n
            CROSS JOIN LATERAL (
                SELECT sum(c.amount_minor) AS total, min(c.currency::text) AS lowest, max(c.currency::text) AS highest,
                       -- a credit that names it in another case is in the total, but proves nothing until it is corrected
                       bool_and({VERIFIED.replace("(bigint)", "(c.id)")} IS TRUE AND c.settlement_ref = s.provider_ref) AS verified
                FROM public.ledger_settlement_receipts c
                WHERE c.provider = s.provider AND upper(c.settlement_ref) = upper(s.provider_ref) AND c.stage = 'bank_credit'
                  AND c.amount_minor > 0
                  AND NOT EXISTS (SELECT 1 FROM public.ledger_settlement_receipts x WHERE x.supersedes_id = c.id)) r
            WHERE s.id = p_settlement), false)
    $$
"""

LINE_USABLE_SQL = """
    CREATE FUNCTION public.ledger_fx_line_usable(p_line bigint) RETURNS boolean
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT COALESCE((
            SELECT public.ledger_settlement_ready(s.provider, st.settled, st.on_hold, st.provider_status)
                   AND public.ledger_fx_settlement_usable(s.id)
            FROM public.ledger_settlement_lines l JOIN public.ledger_settlements s ON s.id = l.settlement_id
            JOIN LATERAL (SELECT t.settled, t.on_hold, t.provider_status FROM public.ledger_settlement_line_states t
                          WHERE t.line_id = l.id ORDER BY t.id DESC LIMIT 1) st ON true
            WHERE l.id = p_line), false)
    $$
"""

RATE_STATE_SQL = f"""
    CREATE FUNCTION public.ledger_fx_rate_state(p_expected bigint, p_actual bigint) RETURNS text
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        -- NULL: inside the owner's recorded limit
        SELECT CASE WHEN p.bp IS NULL THEN 'awaiting_limit'
                    WHEN (abs(p_actual::numeric - p_expected) * 10000 <= p_expected::numeric * p.bp) IS NOT TRUE
                        THEN 'refused_rate_limit' END
        FROM (SELECT (SELECT w.max_rate_change_bp FROM {SWITCH} w WHERE w.max_rate_change_bp IS NOT NULL
                      ORDER BY w.id DESC LIMIT 1) AS bp) p
    $$
"""

# 0094: unknown is not ready, for the hold too; a line of a settlement that is not confirmed is `pending`. Both only where
# a conversion decides the INR: a line of a rupee donation through Razorpay is classed as before (owner 2026-12-23).
def _rupee(provider: str, payment_id: str) -> str:
    return (f"({provider} = 'razorpay' AND EXISTS (SELECT 1 FROM public.ledger_entries r WHERE r.provider = 'razorpay'\n"
            f"                    AND r.provider_payment_id = {payment_id}\n"
            "                    AND r.entry_kind = 'gross_recognized' AND r.currency = 'INR'))")


READY_SQL = _once(_replace_fn(_RECORDS.READY_SQL), "NOT COALESCE(p_on_hold, false)", "NOT COALESCE(p_on_hold, true)")
REMATCH_SQL = _once(_replace_fn(_RECORDS.REMATCH_SQL), """\
        WITH cur AS (""", f"""\
        WITH ok AS MATERIALIZED (  -- once per settlement, not once per line
            SELECT s.id FROM public.ledger_settlements s
            WHERE (p_batch IS NULL AND p_settlements IS NULL OR s.id = ANY(p_settlements)
                   OR s.id IN (SELECT x.settlement_id FROM public.ledger_settlement_lines x WHERE x.batch_id = p_batch))
              AND {CONFIRMED.replace("(bigint)", "(s.id)")}),
        cur AS (""")
REMATCH_SQL = _once(REMATCH_SQL, """\
            CROSS JOIN LATERAL public.ledger_settlement_classify(
""", f"""\
            CROSS JOIN LATERAL (SELECT {_rupee('s.provider', 'l.provider_payment_id')} AS rupee) k
            CROSS JOIN LATERAL public.ledger_settlement_classify(
""")
REMATCH_SQL = _once(REMATCH_SQL, "public.ledger_settlement_ready(s.provider, st.settled, st.on_hold, st.provider_status)) c",
                    "public.ledger_settlement_ready(s.provider, st.settled,\n"
                    "                    CASE WHEN k.rupee THEN COALESCE(st.on_hold, false) ELSE st.on_hold END, st.provider_status)\n"
                    "                AND (k.rupee OR s.id IN (SELECT ok.id FROM ok))) c")
# Every import, every sync that stores something, every receipt and the owner's own call end here, so a
# contradiction is reported when it is stored: no job, no
# switch (owner 2026-12-24). The same reasons as settle and the walkers give, once a day for the same evidence: a line that
# counts anew, or a new receipt where a receipt decides, is another incident and is alerted again.
# shortcut: matches have no index on donation_id; add one if a settlement with many final donations is stored slowly
REMATCH_SQL = _once(REMATCH_SQL, "        RETURN v;\n", f"""\
        INSERT INTO public.system_alerts (source, severity, message, context)
        SELECT 'ledger', 'critical', a.message, jsonb_strip_nulls(jsonb_build_object(
                   'kind', '{_SETTLE.ALERT_KIND}', 'donation_id', a.donation_id::text, 'record_id', a.record_id::text,
                   'match_id', a.match_id, 'receipt_id', k.receipt_id))
        FROM (SELECT h.donation_id, f.id AS record_id, h.match_id,
                     CASE public.ledger_fx_evidence_state(h.donation_id)
                         WHEN 'conflict' THEN CASE WHEN f.id IS NULL THEN 'refused_evidence_conflict'
                                                   ELSE 'refused_conflict' END
                         WHEN 'duplicate' THEN 'refused_duplicate_evidence'
                         WHEN 'unresolved' THEN 'refused_unresolved_evidence'
                         WHEN 'withdrawn' THEN 'evidence_withdrawn' END AS message
              FROM (SELECT o.donation_id, max(o.id) FILTER (WHERE o.class IN ('exact', 'fx_difference')) AS match_id
                    FROM public.ledger_settlement_matches o
                    WHERE o.donation_id IN (
                        SELECT m.donation_id FROM public.ledger_settlement_matches m
                        JOIN public.ledger_settlement_lines l ON l.id = m.line_id
                        JOIN public.ledger_entries g ON g.id = m.ledger_entry_id AND {CONVERTED.format('g')}
                        WHERE p_batch IS NULL AND p_settlements IS NULL OR l.batch_id = p_batch
                              OR l.settlement_id = ANY(p_settlements))
                    GROUP BY o.donation_id
                    HAVING count(DISTINCT o.line_id) > 1 OR EXISTS (  -- one line and no record: nothing to contradict
                        SELECT 1 FROM public.ledger_fx_settlements r WHERE r.donation_id = o.donation_id)) h
              LEFT JOIN public.ledger_fx_settlements f ON f.donation_id = h.donation_id
              OFFSET 0) a  -- each state is asked once
        CROSS JOIN LATERAL (  -- the newest receipt or correction of its settlements, where a receipt decides
            SELECT CASE WHEN a.message IN ('refused_unresolved_evidence', 'evidence_withdrawn') THEN (
                WITH RECURSIVE chain (id) AS (
                    SELECT c.id FROM public.ledger_settlement_matches o
                    JOIN public.ledger_settlement_lines l ON l.id = o.line_id
                    JOIN public.ledger_settlements s ON s.id = l.settlement_id
                    JOIN public.ledger_settlement_receipts c ON c.provider = s.provider AND {_names("c")}
                    WHERE o.donation_id = a.donation_id
                    UNION
                    SELECT x.id FROM public.ledger_settlement_receipts x JOIN chain ON x.supersedes_id = chain.id)
                SELECT max(chain.id) FROM chain) END AS receipt_id) k
        WHERE a.message IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM public.system_alerts x WHERE x.context ->> 'kind' = '{_SETTLE.ALERT_KIND}'
            AND x.context ->> 'donation_id' = a.donation_id::text AND x.message = a.message
            AND (x.context -> 'match_id', x.context -> 'receipt_id')
                IS NOT DISTINCT FROM (to_jsonb(a.match_id), to_jsonb(k.receipt_id))
            AND x.created_at > now() - interval '1 day');
        RETURN v;
""")
# 0094: a correction can name another settlement than the receipt it replaces. Both are reconciled again, and both end with
# the rematch, whose alert is the only one a changed receipt gets: no import and no sync follows it. The rematch takes every
# settlement the corrected receipts ever named, by reference or UTR: how the last correction ends decides for all of them.
RECEIPT_SQL = _once(_replace_fn(_RECORDS.RECEIPT_SQL), "v_recon integer;\n", "v_recon integer; v_old text;\n")
RECEIPT_SQL = _once(RECEIPT_SQL, "                RETURN jsonb_build_object('result', 'already_superseded');\n            END IF;\n",
                    "                RETURN jsonb_build_object('result', 'already_superseded');\n            END IF;\n"
                    "            v_old := v_prev.settlement_ref;\n")
RECEIPT_SQL = _once(RECEIPT_SQL, "        v_recon := public.ledger_settlement_reconcile(p_provider, p_settlement_ref);\n", f"""\
        v_recon := public.ledger_settlement_reconcile(p_provider, p_settlement_ref);
        IF p_supersedes IS NOT NULL AND v_old IS DISTINCT FROM p_settlement_ref THEN
            v_recon := v_recon + public.ledger_settlement_reconcile(p_provider, v_old);
        END IF;
        PERFORM public.ledger_settlement_rematch(NULL, ARRAY(
            WITH RECURSIVE chain (supersedes_id, settlement_ref, reference) AS (
                SELECT c.supersedes_id, c.settlement_ref, c.reference FROM public.ledger_settlement_receipts c
                WHERE c.id = v_id
                UNION ALL
                SELECT c.supersedes_id, c.settlement_ref, c.reference
                FROM public.ledger_settlement_receipts c JOIN chain ON c.id = chain.supersedes_id)
            SELECT s.id FROM public.ledger_settlements s
            WHERE s.provider = p_provider AND EXISTS (
                SELECT 1 FROM chain WHERE {_names("chain")})));
""")

# one bank reference, one receipt: whatever its case
RECEIPT_SQL = _once(RECEIPT_SQL, "AND c.reference = p_reference AND", "AND upper(c.reference) = upper(p_reference) AND")

# 0099: a sync also changes what counts where it stores no batch (a line in conflict, a total that disagrees), and after its
# rematch. Those three ends get their own, so the donation's alert does not wait for the next one. A read that changes
# nothing ends with it too: it finds a donation posted since. A read refused whole for its form changes no evidence.
_AGAIN = ("PERFORM public.ledger_settlement_rematch(NULL, ARRAY(SELECT s.id FROM public.ledger_settlements s\n"
          "                WHERE s.provider = v_provider AND s.provider_ref = p_ref));\n            ")
SYNC_SQL = _replace_fn(_SYNC.APPLY_SQL)
for _end in ("'conflict', 'conflicts'", "'already_applied', 'batch_id'"):
    SYNC_SQL = _once(SYNC_SQL, f"RETURN pg_catalog.jsonb_build_object('result', {_end}",
                     f"{_AGAIN}RETURN pg_catalog.jsonb_build_object('result', {_end}")
SYNC_SQL = _once(SYNC_SQL, "        RETURN pg_catalog.jsonb_build_object('result', 'applied', 'batch_id'",
                 f"        IF v_new > 0 THEN\n            {_AGAIN.rstrip()}\n        END IF;\n"
                 "        RETURN pg_catalog.jsonb_build_object('result', 'applied', 'batch_id'")

# The three administrator reads replaced here (owner 2026-12-23): p_actor is an active administrator with a session that is
# live now, not when the transaction, the statement or the cursor began; only READ COMMITTED sees one ended since then.
_ACTIVE_ADMIN = "SELECT 1 FROM public.users u WHERE u.id = p_actor AND u.role = 'admin' AND u.is_active"
_SIGNED_IN = """SELECT 1 FROM public.sessions live JOIN public.users person ON person.id = live.user_id
                       WHERE person.id = p_actor AND person.role = 'admin' AND person.is_active
                         AND live.revoked_at IS NULL AND live.idle_expires_at > clock_timestamp()
                         AND live.absolute_expires_at > clock_timestamp()"""
_READ_COMMITTED = """
    BEGIN
        IF current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'an administrator read runs at READ COMMITTED only' USING ERRCODE = 'invalid_transaction_state';
        END IF;
"""


PRESENT = "public.admin_session_present(uuid)"
PRESENT_SQL = f"""
    CREATE FUNCTION public.admin_session_present(p_actor uuid) RETURNS boolean
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    -- For reads only: it holds nothing. A write needs the check that a later migration (0135) adds. VOLATILE, or a STABLE
    -- read, a long statement or an open cursor would be answered with the sessions as they were when it began.{_READ_COMMITTED}
        RETURN EXISTS ({_SIGNED_IN});
    END $$
"""


def _signed_in(sql: str, active_admin: str) -> str:
    return _once(_once(sql, f"EXISTS ({active_admin})", "public.admin_session_present(p_actor)"), "\n    BEGIN\n",
                 _READ_COMMITTED)


# the preview: as the import will class it, so a line this file would add to a confirmed settlement undoes it here too
PREVIEW_SQL = _once(_replace_fn(_RECORDS.PREVIEW_SQL), """\
                                 FROM (SELECT c.o_class AS c, count(*) AS n
                                       FROM jsonb_array_elements(p_rows) x (e)
""", f"""\
                                 FROM (WITH ok AS MATERIALIZED (
                                           SELECT s.provider_ref FROM public.ledger_settlements s
                                           WHERE s.provider = p_provider
                                             AND s.provider_ref IN (SELECT y.e ->> 'settlement_ref'
                                                                    FROM jsonb_array_elements(p_rows) y (e))
                                             AND NOT EXISTS (
                                                 SELECT 1 FROM jsonb_array_elements(p_rows) y (e)
                                                 LEFT JOIN public.ledger_settlement_lines l
                                                   ON l.settlement_id = s.id AND l.line_ref = y.e ->> 'line_ref'
                                                 WHERE y.e ->> 'settlement_ref' = s.provider_ref AND l.id IS NULL)
                                             AND {CONFIRMED.replace("(bigint)", "(s.id)")})
                                       SELECT c.o_class AS c, count(*) AS n
                                       FROM jsonb_array_elements(p_rows) x (e)
""")
PREVIEW_SQL = _once(PREVIEW_SQL, """\
                                       CROSS JOIN LATERAL public.ledger_settlement_classify(
""", f"""\
                                       CROSS JOIN LATERAL (SELECT {_rupee('p_provider', "x.e ->> 'provider_payment_id'")} AS rupee) k
                                       CROSS JOIN LATERAL public.ledger_settlement_classify(
""")
PREVIEW_SQL = _once(PREVIEW_SQL, "(x.e ->> 'on_hold')::boolean,",
                    "CASE WHEN k.rupee THEN COALESCE((x.e ->> 'on_hold')::boolean, false)\n"
                    "                                                ELSE (x.e ->> 'on_hold')::boolean END,")
PREVIEW_SQL = _once(PREVIEW_SQL, "x.e ->> 'provider_status')) c\n",
                    "x.e ->> 'provider_status')\n"
                    "                                           AND (k.rupee OR x.e ->> 'settlement_ref' IN\n"
                    "                                                (SELECT ok.provider_ref FROM ok))) c\n")
PREVIEW_SQL = _signed_in(PREVIEW_SQL, "SELECT 1 FROM public.users u WHERE u.id = p_actor AND u.is_active AND u.role = 'admin'")


def _alert(message: str, indent: int) -> str:
    """0098's alert: once per donation and reason per day."""
    pad = " " * indent
    return f"""\
{pad}IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context ->> 'kind' = '{_SETTLE.ALERT_KIND}'
{pad}               AND a.context ->> 'donation_id' = p_donation::text AND a.message = '{message}'
{pad}               AND a.created_at > now() - interval '1 day') THEN
{pad}    INSERT INTO public.system_alerts (source, severity, message, context)
{pad}        VALUES ('ledger', 'critical', '{message}',
{pad}                jsonb_build_object('kind', '{_SETTLE.ALERT_KIND}', 'donation_id', p_donation::text));
{pad}END IF;
"""


def _limited(expected: str, actual: str) -> str:
    return f"""\
        v_limit := public.ledger_fx_rate_state({expected}, {actual});
        IF v_limit = 'refused_rate_limit' THEN
{_alert('refused_rate_limit', 12)}\
        END IF;
        IF v_limit IS NOT NULL THEN
            RETURN v_limit;
        END IF;
"""


# ── the settlement evidence of a foreign donation as it is now (0098's own reading of it, compared with its record) ──
_STANDS = f"""
                       OR z.settlement_ref IS NULL OR {_names("z")}"""
EVIDENCE_SQL = f"""
    CREATE FUNCTION public.ledger_fx_evidence_state(p_donation uuid) RETURNS text
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        -- counted before any bank receipt is asked for: the provider alone can already contradict or repeat itself
        WITH m AS (  -- every match of a line that was ever this donation's; it holds until the line's next one
            SELECT t.id, t.line_id, sl.settlement_id, sl.gross_minor,
                   lead(t.id) OVER (PARTITION BY t.line_id ORDER BY t.id) AS next_id,
                   COALESCE(t.donation_id = p_donation AND t.class IN ('exact', 'fx_difference') AND sl.kind = 'payment'
                            AND sl.currency = 'INR' AND t.ledger_entry_id = (
                                SELECT l.id FROM public.ledger_entries l WHERE l.donation_id = p_donation
                                AND l.entry_kind = 'gross_recognized'), false) AS counts
            FROM public.ledger_settlement_matches t JOIN public.ledger_settlement_lines sl ON sl.id = t.line_id
            WHERE t.line_id IN (SELECT o.line_id FROM public.ledger_settlement_matches o
                                WHERE o.donation_id = p_donation)),
        e AS (SELECT count(*) AS n_lines, count(DISTINCT m.gross_minor) AS n_values, min(m.gross_minor) AS gross,
                     count(*) FILTER (WHERE public.ledger_fx_line_usable(m.line_id)) AS usable
              FROM m WHERE m.counts AND m.next_id IS NULL),
        c AS (SELECT
                  -- two lines counted at the same time once. One that dropped out before the other came is no contradiction
                  EXISTS (SELECT 1 FROM m x JOIN m y ON y.line_id <> x.line_id AND y.id > x.id
                                                    AND (x.next_id IS NULL OR y.id < x.next_id)
                          WHERE x.counts AND y.counts)
                  -- unless a bank receipt ever named the earlier one: a corrected receipt stays in the record, so it counts
                  OR EXISTS (SELECT 1 FROM m x JOIN m y ON y.settlement_id <> x.settlement_id AND y.id > x.id
                             JOIN public.ledger_settlements s ON s.id = x.settlement_id
                             JOIN public.ledger_settlement_receipts r ON r.provider = s.provider AND r.amount_minor > 0
                                                                      AND {_names("r")}
                             WHERE x.counts AND y.counts) AS contradicted,
                  -- a settlement that dropped out still speaks against the one left while its money can still come (the
                  -- provider does not call it failed) or may have come (a bank receipt of it stands, or ended unverified)
                  EXISTS (SELECT 1 FROM m JOIN public.ledger_settlements s ON s.id = m.settlement_id
                          WHERE m.counts
                            AND NOT EXISTS (SELECT 1 FROM m n WHERE n.settlement_id = m.settlement_id
                                            AND n.counts AND n.next_id IS NULL)
                            AND ((SELECT t.status FROM public.ledger_settlement_states t
                                  WHERE t.settlement_id = s.id AND t.status IS NOT NULL ORDER BY t.id DESC LIMIT 1)
                                     IS DISTINCT FROM 'failed'
                                 OR {_open_receipt(_STANDS)})) AS exposed)
        SELECT CASE WHEN e.n_values > 1 OR e.gross <> f.settled_inr_paise THEN 'conflict'
                    WHEN e.n_lines > 1 THEN 'duplicate'  -- the same amount in two settlements (owner 2026-12-23)
                    WHEN e.usable = 1 AND NOT (c.contradicted AND c.exposed) THEN 'agrees'
                    WHEN f.id IS NOT NULL THEN 'withdrawn'
                    -- owner 2026-12-24: a contradiction ends with verified evidence, never because a line stopped counting
                    WHEN c.contradicted THEN 'unresolved'
                    ELSE 'none' END
        FROM e CROSS JOIN c LEFT JOIN public.ledger_fx_settlements f ON f.donation_id = p_donation
    $$
"""

# ── payouts: withhold the one donation, not the creator ──────────────────────────
FIGURES_SQL = _once(_replace_fn(_FIGURES.FIGURES_SQL), "min(l.provider) AS provider, max(l.fee_bp) AS fee_bp,\n",
                    "min(l.provider) AS provider, max(l.fee_bp) AS fee_bp,\n"
                    f"                   bool_or({CONVERTED.format('l')}) AS converted,\n")
FIGURES_SQL = _once(FIGURES_SQL, "AND (pr.hold IS NOT NULL OR 'F-OPEN' = ANY (pr.flags))) AS held,\n", f"""\
AND (pr.hold IS NOT NULL OR 'F-OPEN' = ANY (pr.flags)))
                   -- L-FX-1, Q-115: a converted donation until both shares are at the final rate
                   OR (d.converted AND NOT EXISTS (SELECT 1 FROM {SHARES} fs WHERE fs.donation_id = d.donation_id
                                                 AND fs.settled_at <= p_as_of)) AS held,
""")

# a foreign donation waiting for its settlement is routine: 0075's critical alert stays for PAY-15's own holds
BUILD_SQL = _once(_replace_fn(_FIGURES.BUILD_SQL), "        IF v_block IS NULL AND v_held > 0 THEN\n", """\
        IF v_block IS NULL AND v_held > 0 AND EXISTS (
                SELECT 1 FROM public.donations x JOIN public.donation_reversals pr ON pr.donation_id = x.id
                WHERE x.streamer_id = p_streamer AND (pr.hold IS NOT NULL OR 'F-OPEN' = ANY (pr.flags))) THEN
""")

# 0098: an INR donation through Stripe is not out of scope, it waits for its record; and it is listed as unsettled
RATE_SQL = _once(_replace_fn(_SETTLE.SETTLE_SQL), "        ELSIF g.currency = 'INR' THEN\n",
                 "        ELSIF g.currency = 'INR' AND g.provider <> 'stripe' THEN  -- Q-115\n")
# Two lines of one donation are two settlements' evidence of it (a line read again is the same row, 0094's key), so they are
# refused also when they agree, and before a bank receipt is asked for. One line alone still needs its receipt.
RATE_SQL = _once(RATE_SQL, "               (array_agg(x.id ORDER BY x.line_id))[1]\n"
                           "            INTO v_n, v_values, v_id, v_gross, v_match FROM (",
                 "               (array_agg(x.id ORDER BY x.line_id))[1],\n"
                 "               count(*) FILTER (WHERE public.ledger_fx_line_usable(x.line_id))\n"
                 "            INTO v_n, v_values, v_id, v_gross, v_match, v_usable FROM (")
RATE_SQL = _once(RATE_SQL, "                RETURN 'already_settled';\n", f"""\
                IF v_n > 1 THEN
{_alert('refused_duplicate_evidence', 20)}\
                    RETURN 'refused_duplicate_evidence';
                END IF;
                RETURN 'already_settled';
""")
RATE_SQL = _once(RATE_SQL, "            RETURN 'refused_evidence_conflict';\n        END IF;\n", f"""\
            RETURN 'refused_evidence_conflict';
        ELSIF v_n > 1 THEN
{_alert('refused_duplicate_evidence', 12)}\
            RETURN 'refused_duplicate_evidence';
        ELSIF public.ledger_fx_evidence_state(p_donation) = 'unresolved' THEN
{_alert('refused_unresolved_evidence', 12)}\
            RETURN 'refused_unresolved_evidence';
        ELSIF v_usable = 0 THEN
            RETURN 'awaiting_evidence';
        END IF;
""")
RATE_SQL = _once(RATE_SQL, "        v_match bigint;\n", "        v_match bigint;\n        v_limit text;\n        v_usable integer;\n")
RATE_SQL = _once(RATE_SQL, "        v_diff := e.gross_minor - g.amount_inr_paise;",
                 _limited("g.amount_inr_paise", "e.gross_minor")
                 + "        v_diff := e.gross_minor - g.amount_inr_paise;")
# its walker picks what settle will accept, so a refused donation never holds back the ones behind it
RATES_SQL = _once(_replace_fn(_SETTLE.PENDING_SQL), "            WITH cur AS (", """\
            WITH ok AS MATERIALIZED (
                SELECT s.id FROM public.ledger_settlements s
                WHERE s.provider = 'razorpay' AND public.ledger_fx_settlement_usable(s.id)),
            cur AS (""")
RATES_SQL = _once(RATES_SQL, "sl.gross_minor, sl.currency, sl.kind\n",
                  "sl.gross_minor, sl.currency, sl.kind,\n                       sl.settlement_id\n")
RATES_SQL = _once(RATES_SQL, "SELECT c.ledger_entry_id, count(DISTINCT c.gross_minor) AS n_values,",
                  "SELECT c.ledger_entry_id, count(*) AS n_lines,\n"
                  "                       count(*) FILTER (WHERE c.settlement_id IN (SELECT ok.id FROM ok)) AS usable,\n"
                  "                       count(DISTINCT c.gross_minor) AS n_values,")
RATES_SQL = _once(RATES_SQL, "f.settled_inr_paise AS recorded\n", """\
f.settled_inr_paise AS recorded,
                       ev.n_lines, ev.usable,
                       -- without a receipt settle asks no limit and alerts nothing: such a one must not take a place here
                       ev.usable > 0
                       AND public.ledger_fx_rate_state(g.amount_inr_paise, ev.gross) = 'refused_rate_limit' AS outside
""")
RATES_SQL = _once(RATES_SQL, "WHERE c.record_id IS NULL AND c.n_values = 1 ORDER BY",
                  "WHERE c.record_id IS NULL AND c.n_lines = 1 AND c.usable = 1 AND c.outside IS NOT TRUE\n"
                  "               AND public.ledger_fx_evidence_state(c.donation_id) = 'agrees'\n"
                  "             ORDER BY")
RATES_SQL = _once(RATES_SQL, "(c.n_values > 1 OR (c.record_id",
                  "(c.n_lines > 1 OR (c.record_id IS NULL AND c.outside) OR (c.record_id")
UNSETTLED_SQL = _once(_once(_SETTLE.UNSETTLED_SQL, "g.currency <> 'INR'", CONVERTED.format("g")),
                      "every recognized non-INR donation, Razorpay and Stripe,",
                      "every recognized non-INR donation and every Stripe one (Q-115),")

# the account-level hold: every converted donation of the creator whose figures cannot be trusted
HOLDS_SQL = f"""
    CREATE FUNCTION public.ledger_fx_account_holds(p_streamer uuid)
    RETURNS TABLE (o_donation_id uuid, o_since timestamptz, o_detail text)
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
        WITH d AS (  -- what the ledger holds per converted donation, INR net of refunds and final differences
            SELECT l.donation_id, max(l.posted_at) AS since, max(l.fee_bp) AS fee_bp, max(l.tds_bp) AS tds_bp,
                   sum(l.amount_minor) FILTER (WHERE l.entry_kind = 'gross_recognized') AS minor,
                   sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'gross_recognized') AS booked,
                   COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'gross'
                                                        AND l.entry_kind = 'component_reversal'), 0) AS reversed,
                   COALESCE(sum(v.inr) FILTER (WHERE l.component = 'gross'), 0) AS g,
                   COALESCE(sum(v.inr) FILTER (WHERE l.component = 'creator'), 0) AS c,
                   COALESCE(sum(v.inr) FILTER (WHERE l.component = 'tds'), 0) AS t,
                   COALESCE(sum(v.inr) FILTER (WHERE l.component = 'platform'), 0) AS p,
                   COALESCE(sum(v.inr) FILTER (WHERE l.component = 'commission'), 0) AS k
            FROM public.ledger_entries l
            CROSS JOIN LATERAL (SELECT CASE l.entry_kind WHEN 'component_reversal' THEN -l.amount_inr_paise
                                                         ELSE l.amount_inr_paise END AS inr) v
            WHERE l.streamer_id = p_streamer AND {CONVERTED.format('l')}
            GROUP BY l.donation_id),
        x AS (
            SELECT d.*, (COALESCE(f.final_gross_inr_paise, d.booked)
                         - div(COALESCE(f.final_gross_inr_paise, d.booked)::numeric * d.reversed, d.minor))::bigint AS rest
            FROM d LEFT JOIN {SHARES} f ON f.donation_id = d.donation_id)
        SELECT x.donation_id, x.since,
               CASE WHEN o.evidence IN ('conflict', 'duplicate', 'withdrawn', 'unresolved')
                         THEN 'settlement evidence ' || o.evidence
                    ELSE 'the booked shares are not the approved split of what is left' END
        FROM x CROSS JOIN LATERAL (SELECT public.ledger_fx_evidence_state(x.donation_id) AS evidence) o
        WHERE o.evidence IN ('conflict', 'duplicate', 'withdrawn', 'unresolved')
           OR (x.g = x.rest AND x.c = public.ledger_rule_creator(x.rest, x.fee_bp, x.tds_bp)
               AND x.t = public.ledger_rule_tds(x.rest, x.tds_bp) AND x.p = x.g - x.c - x.t
               AND x.k BETWEEN 0 AND x.p) IS NOT TRUE  -- unknown (no recognition) is not trusted either
    $$
"""
BLOCKS_SQL = _once(_replace_fn(_BLOCKS.IN_FORCE_SQL), """\
        UNION ALL
        SELECT 'donation'::text, b.donation_id,""", f"""\
        UNION ALL
        -- Q-135: a foreign donation whose amount cannot be trusted holds the account, not only itself
        SELECT 'creator'::text, h.o_donation_id, 'fx_unreconciled'::text, h.o_since, h.o_detail
        FROM {HOLDS.replace("(uuid)", "(p_streamer)")} h
        UNION ALL
        SELECT 'donation'::text, b.donation_id,""")
_FX_BRANCH = re.compile(r"(\n +-- L-FX-1): a provisional ECB INR figure.*?( THEN 'fx_unreconciled'(?=\n))", re.S)


def _account_hold(sql: str) -> str:
    """0090's branch keeps its place in the order of reasons; its condition is now the account hold."""
    sql, n = _FX_BRANCH.subn(r"\1, Q-135: an account hold (ledger_fx_account_holds), no longer any foreign donation"
                             r"\n                        WHEN k.fx\2", sql)
    assert n == 1
    return _once(sql, "AS n, COALESCE(bool_or(i.reason = 'gate_closed'), false) AS gate",
                 "AS n, COALESCE(bool_or(i.reason = 'gate_closed'), false) AS gate,\n"
                 "                                       COALESCE(bool_or(i.reason = 'fx_unreconciled'), false) AS fx")


CLOSE_SQL = _account_hold(_EXPORT.CLOSE_SQL)
SUMMARY_SQL = _signed_in(_account_hold(_SUMMARY.SUMMARY_SQL), _ACTIVE_ADMIN)
ENTRIES_SQL = _once(_replace_fn(_READS.ENTRIES_SQL), f"({_READS.KINDS_SQL})", f"({_READS.KINDS_SQL}, '{KIND}', '{REFUND_KIND}')")
ENTRIES_SQL = _signed_in(ENTRIES_SQL, _ACTIVE_ADMIN)

# ── the settlement of the shares ─────────────────────────────────────────────────
APPLY_SQL = f"""
    CREATE FUNCTION public.ledger_fx_shares_settle(p_donation uuid) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        d record;
        f record;
        g record;
        n record;
        k record;
        v_out text;
        v_rest bigint;
        v_c bigint;
        v_t bigint;
        v_k bigint := 0;
        v_bp integer;
        v_limit text;
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- the posters' and 0098's lock: no refund, commission or second settlement interleaves
        PERFORM pg_catalog.pg_advisory_xact_lock({LOCK_SPACE}, pg_catalog.hashtext(p_donation::text));
        v_out := public.ledger_fx_settle(p_donation);  -- records the evidenced rate, or proves the record still holds
        IF v_out NOT IN ('settled', 'settled_zero', 'already_settled') THEN
            RETURN v_out;
        ELSIF public.ledger_fx_evidence_state(p_donation) <> 'agrees' THEN
{_alert('evidence_withdrawn', 12)}\
            RETURN 'evidence_withdrawn';  -- 0098 leaves such a record alone; no share moves on evidence that is gone
        ELSIF EXISTS (SELECT 1 FROM {SHARES} x WHERE x.donation_id = p_donation) THEN
            RETURN 'already_final';
        END IF;
        SELECT x.id, x.settled_inr_paise, x.provisional_inr_paise INTO STRICT f
            FROM public.ledger_fx_settlements x WHERE x.donation_id = p_donation;
        -- a record written before the limit was, or under a wider one
{_limited('f.provisional_inr_paise', 'f.settled_inr_paise')}\
        SELECT l.streamer_id, l.currency, l.amount_minor, l.provider, l.account, l.provider_payment_id,
               l.exchange_rate_id, l.exchange_rate_inr, l.fee_bp, l.tds_bp, l.rule_digest INTO STRICT g
            FROM public.ledger_entries l WHERE l.donation_id = p_donation AND l.entry_kind = 'gross_recognized';
        SELECT pr.hold, e.reversed_after_paise INTO d
            FROM public.donations x
            LEFT JOIN public.donation_reversals pr ON pr.donation_id = x.id
            LEFT JOIN LATERAL (
                SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                ORDER BY ce.id DESC LIMIT 1) e ON true
            WHERE x.id = p_donation;
        -- what the ledger holds now, per component: INR net of refunds
        SELECT COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'gross'
                                                    AND l.entry_kind = 'component_reversal'), 0)::bigint AS reversed,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'gross'), 0)::bigint AS g,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'creator'), 0)::bigint AS c,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'tds'), 0)::bigint AS t,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'platform'), 0)::bigint AS p,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'commission'), 0)::bigint AS k
            INTO n FROM public.ledger_entries l
            CROSS JOIN LATERAL (SELECT CASE l.entry_kind WHEN 'component_reversal' THEN -l.amount_inr_paise
                                                         ELSE l.amount_inr_paise END AS inr) v
            WHERE l.donation_id = p_donation;
        IF d.hold IS NOT NULL THEN
            RETURN 'held';  -- frozen while PAY-15 holds it, as the posters
        ELSIF LEAST(GREATEST(COALESCE(d.reversed_after_paise, 0), 0), g.amount_minor) <> n.reversed THEN
            RETURN 'reversal_pending';  -- the ledger has not mirrored PAY-15 yet: what is left is unknown
        END IF;
        v_rest := f.settled_inr_paise - div(f.settled_inr_paise::numeric * n.reversed, g.amount_minor)::bigint;
        v_c := public.ledger_rule_creator(v_rest, g.fee_bp, g.tds_bp);
        v_t := public.ledger_rule_tds(v_rest, g.tds_bp);
        IF v_c + v_t > v_rest THEN
            RETURN 'refused_rule_bounds';  -- only reachable with TDS > 0 (L-TDS-1): no share moves
        END IF;
        -- Q-134: the donation's recorded rate on the final gross, both ways, capped by the platform share and the ceiling
        SELECT a.applied_bp AS bp, a.affiliation_id INTO k FROM public.agency_commission_accruals a
            WHERE a.donation_id = p_donation;
        IF FOUND THEN
            SELECT LEAST(k.bp, y.ceiling_bp) INTO v_bp FROM public.agency_commission_policy y WHERE y.ceiling_bp IS NOT NULL;
            IF v_bp IS NULL THEN
                RETURN 'no_ceiling';  -- fail closed: no share moves, the donation stays withheld
            END IF;
            v_k := LEAST(public.ledger_rule_tds(v_rest, v_bp), v_rest - v_c - v_t) - n.k;
        END IF;
        INSERT INTO {SHARES} (donation_id, streamer_id, settlement_id, final_gross_inr_paise, reversed_minor,
                gross_change_paise, creator_change_paise, tds_change_paise, platform_change_paise, commission_change_paise,
                commission_bp)
            VALUES (p_donation, g.streamer_id, f.id, f.settled_inr_paise, n.reversed, v_rest - n.g, v_c - n.c,
                    v_t - n.t, v_rest - v_c - v_t - n.p, v_k, v_bp);
        INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                source_version, agreement_id, rate_bp, rule_digest)
            SELECT p_donation, g.streamer_id, '{KIND}', s.component, g.currency, 0, s.inr, g.provider, g.account,
                   g.provider_payment_id, g.exchange_rate_id, g.exchange_rate_inr, f.id,
                   CASE s.component WHEN 'commission' THEN k.affiliation_id END,
                   CASE s.component WHEN 'commission' THEN v_bp END, g.rule_digest
            FROM (VALUES ('gross', v_rest - n.g), ('creator', v_c - n.c), ('tds', v_t - n.t),
                         ('platform', v_rest - v_c - v_t - n.p), ('commission', v_k)) AS s(component, inr)
            WHERE s.inr <> 0;
        RETURN 'final';
    END $$
"""

# Q-133: what the refunds really cost, from their own settlement lines. Cumulative, so rounding never adds up twice.
REFUND_SQL = f"""
    CREATE FUNCTION public.ledger_fx_refund_settle(p_donation uuid) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        g record;
        e record;
        p record;
        d record;
        v_final bigint;
        v_reversed bigint;
        v_change bigint;
        v_id bigint;
        v_limit text;
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock({LOCK_SPACE}, pg_catalog.hashtext(p_donation::text));
        SELECT f.final_gross_inr_paise INTO v_final FROM {SHARES} f WHERE f.donation_id = p_donation;
        IF NOT FOUND THEN
            RETURN 'not_final';  -- the shares first: the final gross is what a refund is measured against
        END IF;
        SELECT l.streamer_id, l.currency, l.amount_minor, l.amount_inr_paise, l.provider, l.account,
               l.provider_payment_id, l.exchange_rate_id, l.exchange_rate_inr, l.rule_digest INTO STRICT g
            FROM public.ledger_entries l WHERE l.donation_id = p_donation AND l.entry_kind = 'gross_recognized';
        SELECT pr.hold, (SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                         WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                         ORDER BY ce.id DESC LIMIT 1) AS pay15,
               (SELECT COALESCE(sum(l.amount_minor), 0) FROM public.ledger_entries l WHERE l.donation_id = x.id
                AND l.entry_kind = 'component_reversal' AND l.component = 'gross') AS mirrored INTO d
            FROM public.donations x LEFT JOIN public.donation_reversals pr ON pr.donation_id = x.id
            WHERE x.id = p_donation;
        IF d.hold IS NOT NULL THEN
            RETURN 'held';
        ELSIF LEAST(GREATEST(COALESCE(d.pay15, 0), 0), g.amount_minor) <> d.mirrored THEN
            RETURN 'reversal_pending';  -- the shares' reversal is posted first, as in ledger_fx_shares_settle
        ELSIF EXISTS (SELECT 1 FROM public.payment_integrity_current c WHERE c.donation_id = p_donation
                      AND c.provider_payment_id = g.provider_payment_id AND c.kind = 'refund' AND c.conflicting) THEN
            RETURN 'missing_evidence';  -- Q-115: contradictory evidence of a refund, whatever its shown status
        END IF;
        -- every processed refund of the completing payment, with its settled INR lines by refund id (one each)
        SELECT COALESCE(sum(r.amount_paise), 0)::bigint AS minor, COALESCE(sum(x.taken), 0)::bigint AS taken,
               count(*) AS refunds, count(*) FILTER (WHERE x.n = 1) AS evidenced,
               count(*) FILTER (WHERE x.n > 1 OR r.currency <> g.currency) AS doubled,
               array_agg(x.line_id ORDER BY x.line_id) FILTER (WHERE x.n = 1) AS lines
            INTO e FROM public.payment_integrity_current r
            CROSS JOIN LATERAL (
                SELECT count(*) AS n, min(sl.id) AS line_id, -sum(sl.gross_minor) AS taken
                FROM public.ledger_settlement_lines sl JOIN public.ledger_settlements s ON s.id = sl.settlement_id
                WHERE s.provider = g.provider AND sl.kind = 'refund' AND sl.line_ref = r.provider_ref
                  AND sl.provider_payment_id = g.provider_payment_id AND sl.currency = 'INR'
                  AND public.ledger_fx_line_usable(sl.id)) x
            WHERE r.donation_id = p_donation AND r.provider_payment_id = g.provider_payment_id
              AND r.kind = 'refund' AND r.status = 'processed';
        IF e.refunds = 0 THEN
            RETURN 'no_refund';
        END IF;
        SELECT q.refunded_minor, q.difference_paise, q.evidence_line_ids INTO p
            FROM {REFUNDS} q WHERE q.donation_id = p_donation ORDER BY q.id DESC LIMIT 1;
        -- one refund settled twice or in another currency, more refunded than the ledger reversed, or what was recorded
        -- is no longer what the evidence says: never guessed
        IF e.doubled > 0 OR e.minor > d.mirrored
           OR (p.refunded_minor IS NOT NULL AND (e.minor < p.refunded_minor
                                                 OR NOT p.evidence_line_ids <@ COALESCE(e.lines, ARRAY[]::bigint[]))) THEN
{_alert('refused_refund_evidence', 12)}\
            RETURN 'refused_refund_evidence';
        ELSIF e.evidenced < e.refunds OR e.minor IS NULL THEN
            RETURN 'missing_evidence';  -- missing, never zero; nothing is recorded
        ELSIF p.refunded_minor = e.minor THEN
            RETURN 'already_recorded';
        END IF;
{_limited('div(g.amount_inr_paise::numeric * e.minor, g.amount_minor)::bigint', 'e.taken')}\
        v_reversed := div(v_final::numeric * e.minor, g.amount_minor)::bigint;
        v_change := v_reversed - e.taken - COALESCE(p.difference_paise, 0);
        INSERT INTO {REFUNDS} (donation_id, refunded_minor, reversed_inr_paise, refund_inr_paise, difference_paise,
                               change_paise, evidence_line_ids)
            VALUES (p_donation, e.minor, v_reversed, e.taken, v_reversed - e.taken, v_change, e.lines) RETURNING id INTO v_id;
        IF v_change <> 0 THEN
            INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                    amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                    source_version, rule_digest)
                VALUES (p_donation, g.streamer_id, '{REFUND_KIND}', 'fx', g.currency, 0, v_change, g.provider, g.account,
                        g.provider_payment_id, g.exchange_rate_id, g.exchange_rate_inr, v_id, g.rule_digest);
        END IF;
        RETURN 'refund_recorded';
    END $$
"""

PENDING_SQL = f"""
    CREATE FUNCTION public.ledger_fx_shares_settle_pending(p_max integer) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        r record;
        v_out text;
        v_final integer := 0;
        v_counts jsonb := '{{}}'::jsonb;
    BEGIN
        IF p_max IS NULL OR p_max < 1 OR p_max > 1000 THEN
            RAISE EXCEPTION 'max is between 1 and 1000' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- 0098's walker (ledger_fx_settle_pending) writes the records; this one follows them, oldest first.
        -- shortcut: a waiting one (held, refund not mirrored, conflict) is visited every pass; page it if many wait
        FOR r IN SELECT f.donation_id FROM public.ledger_fx_settlements f
                 WHERE NOT EXISTS (SELECT 1 FROM {SHARES} s WHERE s.donation_id = f.donation_id) ORDER BY f.id
        LOOP
            v_out := public.ledger_fx_shares_settle(r.donation_id);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
            v_final := v_final + (v_out = 'final')::integer;
            EXIT WHEN v_final >= p_max;
        END LOOP;
        -- a final donation whose evidence no longer counts, or says something else: settle alerts it (once a day), moves
        -- nothing. shortcut: every final donation is read each pass; keep a cursor if they grow into the many thousands
        FOR r IN SELECT s.donation_id FROM {SHARES} s
                 WHERE public.ledger_fx_evidence_state(s.donation_id) <> 'agrees' ORDER BY s.donation_id
        LOOP
            v_out := public.ledger_fx_shares_settle(r.donation_id);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
        END LOOP;
        v_final := 0;
        -- the refunds of final donations whose rate difference is not recorded (a missing one is counted every pass)
        FOR r IN SELECT s.donation_id FROM {SHARES} s
                 JOIN public.payment_integrity_current c ON c.donation_id = s.donation_id AND c.kind = 'refund'
                                                        AND c.status = 'processed'
                 GROUP BY s.donation_id, s.settled_at
                 HAVING sum(c.amount_paise) IS DISTINCT FROM (SELECT max(q.refunded_minor) FROM {REFUNDS} q
                                                              WHERE q.donation_id = s.donation_id)
                     -- or whose recorded cost rests on a line that no longer counts
                     OR EXISTS (SELECT 1 FROM {REFUNDS} q CROSS JOIN LATERAL unnest(q.evidence_line_ids) y (line_id)
                                WHERE q.donation_id = s.donation_id AND NOT public.ledger_fx_line_usable(y.line_id))
                 ORDER BY s.settled_at, s.donation_id
        LOOP
            v_out := public.ledger_fx_refund_settle(r.donation_id);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
            v_final := v_final + (v_out = 'refund_recorded')::integer;
            EXIT WHEN v_final >= p_max;
        END LOOP;
        RETURN v_counts;
    END $$
"""

SETTER_SQL = f"""
    CREATE FUNCTION public.ledger_set_fx_shares(p_on boolean, p_max_rate_change_bp integer, p_operator text,
                                                p_approval_reference text, p_reason text)
    RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF p_on IS NULL THEN
            RAISE EXCEPTION 'on or off must be given' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        INSERT INTO {SWITCH} (enabled, max_rate_change_bp, operator, approval_reference, reason)
        -- its CHECKs refuse a blank value, and switching on without a limit
        VALUES (p_on, p_max_rate_change_bp, p_operator, p_approval_reference, p_reason);
        RETURN p_on;
    END $$
"""

GATED_SQL = f"""
    CREATE FUNCTION public.ledger_fx_shares_pending_gated(p_max integer)
    RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_rates jsonb;
    BEGIN
        -- the newest switch row is the state; no row = off (the migration inserts none)
        IF NOT COALESCE((SELECT s.enabled FROM {SWITCH} s ORDER BY s.id DESC LIMIT 1), false) THEN
            RETURN '{{"disabled": 0}}'::jsonb;
        END IF;
        v_rates := public.ledger_fx_settle_pending(p_max);  -- the records first: the shares follow them
        RETURN jsonb_build_object('rates', v_rates, 'shares', public.ledger_fx_shares_settle_pending(p_max));
    END $$
"""

ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        t text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            IF has_table_privilege(g, '{SWITCH}', 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') THEN
                bad := bad || format('%s on the switch', g);
            END IF;
            IF has_function_privilege(g, '{GATED}', 'EXECUTE') <> (g = '{POSTER}') THEN
                bad := bad || format('%s EXECUTE the gated walker', g);
            END IF;
            FOREACH t IN ARRAY ARRAY['{SHARES}', '{REFUNDS}'] LOOP
                IF has_table_privilege(g, t, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                   OR has_table_privilege(g, t, 'SELECT') <> (g = 'hyperchat_readonly') THEN
                    bad := bad || format('%s on %s', g, t);
                END IF;
            END LOOP;
            FOREACH t IN ARRAY ARRAY[{", ".join(f"'{x}'" for x in RULES)},
                                     '{APPLY}', '{PENDING}', '{REFUND}', '{HOLDS}', '{EVIDENCE}', '{SETTER}',
                                     '{_SETTLE.SETTLE}',
                                     '{_SETTLE.PENDING}', '{_BLOCKS.IN_FORCE}'] LOOP
                IF has_function_privilege(g, t, 'EXECUTE') THEN
                    bad := bad || format('%s EXECUTE %s', g, t);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0122 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    for sql in TABLE_SQL:
        op.execute(sql)
    for table in TABLES:
        name = table.removeprefix("public.")
        op.execute(f"CREATE TRIGGER {name}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {name}_append_only_truncate BEFORE TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"REVOKE ALL ON {table} FROM {EVERYONE}")  # 0007's default privileges
        if table != SWITCH:
            op.execute(f"GRANT SELECT ON {table} TO hyperchat_readonly")
    for table in FENCED:  # the payout figures or blocks read it: every writer takes the payout lock shared (0097's fence)
        name = table.removeprefix("public.")
        op.execute(f"CREATE TRIGGER {name}_payout_fence AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.payout_source_fence()")
    for name, after in CHECKS:
        if name in _BEFORE:
            op.execute(f"ALTER TABLE public.ledger_entries DROP CONSTRAINT {name}")
        op.execute(f"ALTER TABLE public.ledger_entries ADD CONSTRAINT {name} CHECK ({after})")
    _accrual_check(_APPLIED.format("<=") + " AND applied_bp > 0")
    op.execute(PRESENT_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {PRESENT} FROM {EVERYONE}")
    for sql in (POST_SQL, POST_STRIPE_SQL, STATE_SQL, COMMISSION_SQL, MARGIN_SQL, CONFIRMED_SQL,
                VERIFIED_SQL, USABLE_SQL, READY_SQL, LINE_USABLE_SQL, RATE_STATE_SQL, REMATCH_SQL, RECEIPT_SQL, SYNC_SQL, PREVIEW_SQL,
                EVIDENCE_SQL,
                FIGURES_SQL, BUILD_SQL, HOLDS_SQL,
                RATE_SQL, RATES_SQL, UNSETTLED_SQL,
                BLOCKS_SQL, CLOSE_SQL, SUMMARY_SQL, ENTRIES_SQL, APPLY_SQL, REFUND_SQL, PENDING_SQL, SETTER_SQL,
                GATED_SQL):  # a replaced function keeps its owner and grants
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {APPLY}, {PENDING}, {REFUND}, {HOLDS}, {EVIDENCE}, {SETTER}, {GATED}, {', '.join(RULES)} "
               f"FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {GATED} TO {POSTER}")
    op.execute(SELF_CHECK_SQL)
    op.execute(f"SELECT {_RECORDS.REMATCH.replace('(bigint, bigint[])', '(NULL, NULL)')}")  # stored matches, by the new rule


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {SHARES}) OR EXISTS (SELECT 1 FROM {SWITCH}) THEN
                RAISE EXCEPTION 'downgrade of 0122 refused: final shares or a switch change are recorded (rollback of a '
                                'deployed ledger is a restore; the operational stop is the switch)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {GATED}, {SETTER}, {PENDING}, {REFUND}, {APPLY}")
    for sql in (_LEDGER.POST_SQL, _STRIPE.POST_SQL, _SEAMS.STATE_SQL, _COMMISSION.POST_SQL, _MARGINS.MARGIN_VIEW_SQL,
                _FIGURES.FIGURES_SQL, _FIGURES.BUILD_SQL, _SETTLE.SETTLE_SQL, _SETTLE.PENDING_SQL,
                _SETTLE.UNSETTLED_SQL, _RECORDS.READY_SQL, _RECORDS.REMATCH_SQL, _RECORDS.RECEIPT_SQL, _SYNC.APPLY_SQL,
                _RECORDS.PREVIEW_SQL,
                _BLOCKS.IN_FORCE_SQL, _EXPORT.CLOSE_SQL,
                _SUMMARY.SUMMARY_SQL, _READS.ENTRIES_SQL):
        op.execute(_replace_fn(sql))
    op.execute(f"DROP FUNCTION {HOLDS}, {EVIDENCE}, {', '.join(RULES)}")
    op.execute(f"DROP FUNCTION {PRESENT}")  # after the reads that call it are restored
    op.execute(f"SELECT {_RECORDS.REMATCH.replace('(bigint, bigint[])', '(NULL, NULL)')}")  # and by 0094's again
    for table in FENCED[1:]:
        op.execute(f"DROP TRIGGER {table.removeprefix('public.')}_payout_fence ON {table}")
    for name, _ in reversed(CHECKS):
        op.execute(f"ALTER TABLE public.ledger_entries DROP CONSTRAINT {name}")
        if name in _BEFORE:
            op.execute(f"ALTER TABLE public.ledger_entries ADD CONSTRAINT {name} CHECK ({_BEFORE[name]})")
    _accrual_check(_APPLIED.format("="))
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE {table}")
