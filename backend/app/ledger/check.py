"""The read-only L1-L6 ledger checker (02-SHARED-LEDGER §3), separate from the PAY-15 verifier.
python -m app.ledger.check
as hyperchat_readonly: it only reads, prints one canonical JSON report with its sha256 digest, and exits 1 on any
invariant violation (0 otherwise). A poster that has not caught up yet is reported as `behind`, never as a violation.

  L1  per donation, in the payment currency's minor units and in INR paise: gross = creator + tds + platform at
      recognition and in the cumulative reversal; one consistent rate snapshot; the allocation is the approved OD-L1
      rule at that snapshot (creator_share / tds_share below) and the cumulative reversal is the original minus the
      rule on what remains; no slice goes below zero net of reversals. Once the shares are final (0122) the INR net of
      every entry is the rule on what remains of the SETTLED gross; before that no final-share entry may exist.
  L2  0 <= commission <= platform, net of reversals (no commission is posted at L1: Partner, G8). A 0 % creator has
      no platform share, so no commission is possible for one.
  L3  the ledger's cumulative reversal is PAY-15's: the gross reversal equals the target it was posted to, its INR is
      exactly PAY-15's figure (app.payments.figures.REVERSED_INR) at that target (once final: the gross left is the
      settled gross less that target pro rata), and, unless PAY-15 holds the donation
      or has a newer accounting event than the ledger mirrored (behind), it equals donation_reversals now.
  L4  every entry's donation exists, is paid, and matches the entry's creator, payment, provider, account and
      currency; the recognized gross is the donation's captured amount and amount_inr.
  L5  not applicable at L1: no payout instruction exists (none can: the schema has no payout kind).
  L6  no entry for an imported legacy donation (PAY15-D8: its history is the cutover opening balance).
  L7  (0083, NEW-L1) every non-INR Stripe recognition has exactly one provisional FX record, explaining its gross and
      amount_inr at the donation's own rate snapshot; no other donation has one, and no record lacks its recognition.
      Final shares (0122) stand on exactly their donation's settlement record. A settlement record (0098) states its
      own recognition's currency, amount and provisional INR, and its one fx entry is its difference (none when zero).
  L8  (0094, settlement records) every settlement match that names a ledger entry names the real gross recognition of the
      donation it says, in the line's provider and for the line's payment id. Findings list match ids, not donations.
"""

import argparse
import hashlib
import json
import sys

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from app.payments.figures import REVERSED_INR

CHECKER_VERSION = "L1.7"
ROLE = "hyperchat_readonly"
MAX_LISTED = 100  # donation ids listed per finding (the count is always complete)

def creator_share(gross: int, fee_bp: int, tds_bp: int) -> int:
    """OD-L1 (owner 2026-12-03): round half away from zero of gross * (10000 - fee - tds) / 10000, exact integers."""
    return (2 * gross * (10000 - fee_bp - tds_bp) + 10000) // 20000


def tds_share(gross: int, tds_bp: int) -> int:
    """OD-L1: round half away from zero of gross * tds / 10000, exact integers. The platform gets the remainder."""
    return (2 * gross * tds_bp + 10000) // 20000


def _sums() -> str:
    """g / p / c / t / k: recognized gross, platform, creator, tds, commission; rg / rp / rc / rt / rk: their cumulative
    reversals; each in minor units and (suffix _inr) INR paise. fg_inr / ...: the INR their final rate added (0122)."""
    out = []
    for short, component in (("g", "gross"), ("p", "platform"), ("c", "creator"), ("t", "tds"), ("k", "commission")):
        for prefix, kind in (("", "NOT IN ('component_reversal', 'fx_final_share', 'held_move')"), ("r", "= 'component_reversal'"),
                             ("f", "= 'fx_final_share'")):
            for suffix, column in (("", "amount_minor"), ("_inr", "amount_inr_paise")):
                out.append(f"COALESCE(sum(l.{column}) FILTER (WHERE l.entry_kind {kind} AND l.component = "
                           f"'{component}'), 0) AS {prefix}{short}{suffix}")
    # m*: what 0123 moved out of each share, and `held`, into which it went; m*_inr as above
    for short, component in (("p", "platform"), ("c", "creator"), ("t", "tds"), ("k", "commission"), ("h", "held")):
        for suffix, column in (("", "amount_minor"), ("_inr", "amount_inr_paise")):
            out.append(f"COALESCE(sum(l.{column}) FILTER (WHERE l.entry_kind = 'held_move' AND l.component = "
                       f"'{component}'), 0) AS m{short}{suffix}")
    return ",\n               ".join(out)


# One row per donation with ledger entries: the ledger's sums, the donation, PAY-15's state and its newest accounting
# event. REVERSED_INR is evaluated on the donation `d` with `dr` bound to the ledger's own posted target, so L3's INR
# check is PAY-15's formula verbatim.
LEDGER_ROWS = f"""
    WITH s AS (
        SELECT l.donation_id,
               count(DISTINCT l.streamer_id) AS streamers, min(l.streamer_id::text) AS streamer_id,
               count(DISTINCT l.provider_payment_id) AS payments, min(l.provider_payment_id) AS provider_payment_id,
               count(DISTINCT (l.provider, l.account, l.currency)) AS provenances, min(l.provider) AS provider,
               min(l.account) AS account, min(l.currency::text) AS currency,
               count(*) FILTER (WHERE l.entry_kind IN ('gross_recognized', 'platform_allocation',
                                                       'creator_entitlement', 'tds_withheld')) AS recognitions,
               count(DISTINCT (l.fee_bp, l.tds_bp)) FILTER (WHERE l.fee_bp IS NOT NULL) AS snapshots,
               min(l.fee_bp) AS fee_bp, min(l.tds_bp) AS tds_bp,
               {_sums()},
               max(l.source_version) FILTER (WHERE l.entry_kind = 'component_reversal') AS last_source,
               (array_agg(l.reversed_target_minor ORDER BY l.source_version DESC)
                    FILTER (WHERE l.entry_kind = 'component_reversal'))[1] AS target,
               max(l.id) FILTER (WHERE l.entry_kind = 'held_move')
                   > max(l.id) FILTER (WHERE l.entry_kind <> 'held_move' AND l.component <> 'fx') AS move_is_last
        FROM public.ledger_entries l GROUP BY l.donation_id
    )
    SELECT s.*, d.id IS NOT NULL AS found, d.streamer_id::text AS d_streamer, d.payment_status, d.payment_provider,
           d.payment_account, d.provider_payment_id AS d_payment, d.currency::text AS d_currency,
           d.legacy_source_table IS NOT NULL AS imported, d.moderation_status,
           (d.amount * 100)::bigint AS d_gross, (d.amount_inr * 100)::bigint AS d_gross_inr,
           (SELECT ({REVERSED_INR} * 100)::bigint
              FROM (SELECT s.target AS applied_reversed_paise) dr) AS want_rg_inr,
           pr.applied_reversed_paise AS pay15_applied, pr.hold AS pay15_hold,
           (SELECT max(ce.id) FROM public.donation_credit_events ce
             WHERE ce.donation_id = s.donation_id AND ce.reversed_after_paise IS NOT NULL) AS pay15_event,
           f.donation_id IS NOT NULL AS fx, f.amount_minor AS fx_minor, f.amount_inr_paise AS fx_inr,
           f.exchange_rate_id AS fx_rate_id, f.exchange_rate_inr AS fx_rate, d.exchange_rate_id AS d_rate_id,
           d.exchange_rate_inr AS d_rate,
           sh.final_gross_inr_paise AS final_inr,
           sh.donation_id IS NOT NULL AND (st.donation_id, st.settled_inr_paise)
               IS DISTINCT FROM (sh.donation_id, sh.final_gross_inr_paise) AS final_unfounded
    FROM s
    LEFT JOIN public.donations d ON d.id = s.donation_id
    LEFT JOIN public.donation_reversals pr ON pr.donation_id = s.donation_id
    LEFT JOIN public.ledger_fx_provisional f ON f.donation_id = s.donation_id
    LEFT JOIN public.ledger_fx_share_settlements sh ON sh.donation_id = s.donation_id
    LEFT JOIN public.ledger_fx_settlements st ON st.id = sh.settlement_id
    ORDER BY s.donation_id
"""

# paid V2 donations a poster has not recognized yet (each poster's scope; reported as behind): Razorpay (0067) and
# Stripe attempts of a donation intent (0083). The shadow comparison (app.ledger.shadow) counts by the same rule.
UNRECOGNIZED_DONATIONS = """
    FROM public.donations d
    WHERE d.payment_status = 'success' AND d.legacy_source_table IS NULL
      AND ((d.payment_provider = 'razorpay' AND d.payment_account = 'primary')
           OR (d.payment_provider = 'stripe' AND d.payment_account = 'stripe' AND d.intent_id IS NOT NULL))
      AND d.provider_order_id IS NOT NULL AND d.provider_payment_id <> ''
      AND NOT EXISTS (SELECT 1 FROM public.ledger_entries l
                      WHERE l.donation_id = d.id AND l.entry_kind = 'gross_recognized')
"""
UNRECOGNIZED = f"SELECT count(*) {UNRECOGNIZED_DONATIONS}"

# settlement matches whose ledger entry is not the recognition they claim (L8)
SETTLEMENT_ORPHANS = """
    SELECT m.id::text AS id FROM public.ledger_settlement_matches m
    WHERE m.ledger_entry_id IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM public.ledger_entries e
                      JOIN public.ledger_settlement_lines l ON l.id = m.line_id
                      JOIN public.ledger_settlements s ON s.id = l.settlement_id
                      WHERE e.id = m.ledger_entry_id AND e.entry_kind = 'gross_recognized'
                        AND e.donation_id = m.donation_id AND e.provider = s.provider
                        AND e.provider_payment_id = l.provider_payment_id)
"""

# L7, per donation once: provisional FX records the ledger never recognized; settlement records (0098) that do not state
# their own recognition, or whose difference is not their entry; and settlement entries without their record
FX_ORPHANS = """
    SELECT f.donation_id::text AS donation_id FROM public.ledger_fx_provisional f
    WHERE NOT EXISTS (SELECT 1 FROM public.ledger_entries l
                      WHERE l.donation_id = f.donation_id AND l.entry_kind = 'gross_recognized')
    UNION
    SELECT f.donation_id::text FROM public.ledger_fx_settlements f
    WHERE NOT EXISTS (SELECT 1 FROM public.ledger_entries l
                      WHERE l.id = f.gross_entry_id AND l.entry_kind = 'gross_recognized'
                        AND (l.donation_id, l.provider, l.currency, l.amount_minor, l.amount_inr_paise)
                            = (f.donation_id, f.provider, f.currency, f.amount_minor, f.provisional_inr_paise))
       OR f.difference_paise <> (SELECT COALESCE(sum(l.amount_inr_paise), 0) FROM public.ledger_entries l
                                 WHERE l.donation_id = f.donation_id AND l.entry_kind = 'fx_settlement_adjustment')
    UNION
    SELECT l.donation_id::text FROM public.ledger_entries l
    WHERE l.entry_kind = 'fx_settlement_adjustment'
      AND NOT EXISTS (SELECT 1 FROM public.ledger_fx_settlements f
                      WHERE f.id = l.source_version AND f.donation_id = l.donation_id)
"""

# 0122 (Q-133), per final donation: `missing` when a processed refund's real cost has no evidence recorded yet (reported,
# never counted as zero); `unfounded` when its difference entries are not what its newest record says (L7)
REFUND_COSTS = """
    SELECT s.donation_id::text AS donation_id, i.refunded IS DISTINCT FROM q.refunded_minor AS missing,
           COALESCE(q.difference_paise, 0) <> COALESCE(e.booked, 0) AS unfounded
    FROM public.ledger_fx_share_settlements s
    LEFT JOIN LATERAL (SELECT sum(c.amount_paise) AS refunded FROM public.payment_integrity_current c
                       WHERE c.donation_id = s.donation_id AND c.kind = 'refund' AND c.status = 'processed') i ON true
    LEFT JOIN LATERAL (SELECT x.refunded_minor, x.difference_paise FROM public.ledger_fx_refund_settlements x
                       WHERE x.donation_id = s.donation_id ORDER BY x.id DESC LIMIT 1) q ON true
    LEFT JOIN LATERAL (SELECT sum(l.amount_inr_paise) AS booked FROM public.ledger_entries l
                       WHERE l.donation_id = s.donation_id AND l.entry_kind = 'fx_refund_difference') e ON true
    WHERE i.refunded IS NOT NULL OR q.refunded_minor IS NOT NULL OR e.booked IS NOT NULL
"""

# 0123 (Q-25), per rejected donation the ledger recognized, and per donation whose money is held: what is held, and
# whether it was already paid out when it was rejected (nothing moves then: the owner decides)
HELD_FUNDS = """
    SELECT l.donation_id::text AS donation_id, d.moderation_status = 'rejected' AS rejected,
           COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'held'), 0)::bigint AS held_inr_paise,
           COALESCE(sum(CASE l.entry_kind WHEN 'component_reversal' THEN -l.amount_inr_paise ELSE l.amount_inr_paise END)
                    FILTER (WHERE l.component = 'gross'), 0)::bigint AS left_inr_paise,
           d.moderation_status = 'rejected' AND public.ledger_payout_exported(l.donation_id, now()) AS paid_out
    FROM public.ledger_entries l JOIN public.donations d ON d.id = l.donation_id
    WHERE d.moderation_status = 'rejected'
       OR EXISTS (SELECT 1 FROM public.ledger_held_moves m WHERE m.donation_id = l.donation_id)
    GROUP BY l.donation_id, d.moderation_status
"""


def _final_left(r) -> int:
    """The INR gross left at the final rate: the settled gross less the reversed part, pro rata (floored as PAY-15)."""
    return r["final_inr"] - r["final_inr"] * (r["target"] or 0) // r["g"]


def _final_shares(r) -> bool:
    """0122: the INR net of every entry is the approved rule on what remains of the settled gross."""
    net = {k: r[f"{k}_inr"] - r[f"r{k}_inr"] + r[f"f{k}_inr"] for k in ("g", "c", "t", "p")}
    left = _final_left(r)
    c, t = creator_share(left, r["fee_bp"], r["tds_bp"]), tds_share(left, r["tds_bp"])
    return net == {"g": left, "c": c, "t": t, "p": left - c - t} and min(net.values()) >= 0


def _l1(r) -> bool:
    if r["recognitions"] != 4 or r["snapshots"] != 1:
        return False
    fee, tds = r["fee_bp"], r["tds_bp"]
    final = r["final_inr"] is not None
    if not final and any(r[f"f{k}_inr"] for k in ("g", "p", "c", "t", "k")):
        return False  # a final share without its settlement
    for u, reversed_ in (("", r["target"] or 0), ("_inr", r["want_rg_inr"] or 0)):
        g, p, c, t, rg, rp, rc, rt = (r[f"{k}{u}"] for k in ("g", "p", "c", "t", "rg", "rp", "rc", "rt"))
        if g != p + c + t or (c, t) != (creator_share(g, fee, tds), tds_share(g, tds)):
            return False  # the allocation is the approved rule at the snapshot
        if u and final:
            return rg == rp + rc + rt and _final_shares(r)  # a reversal posted since is at the final rate
        if not (rg == rp + rc + rt and 0 <= rg <= g and min(c - rc, t - rt, p - rp) >= 0):
            return False
        rest = g - reversed_
        expect = (c - creator_share(rest, fee, tds), t - tds_share(rest, tds))
        if r["target"] is not None and (rc, rt) != expect:
            return False  # the cumulative reversal is the original minus the rule on what remains
    return True


def _l2(r) -> bool:
    return (0 <= r["k"] - r["rk"] <= r["p"] - r["rp"]
            and 0 <= r["k_inr"] - r["rk_inr"] + r["fk_inr"] <= r["p_inr"] - r["rp_inr"] + r["fp_inr"])


def _l3(r) -> str | None:
    """None (holds), 'violation', 'behind' or 'held'."""
    target = r["target"] or 0
    inr_ok = (r["g_inr"] - r["rg_inr"] + r["fg_inr"] == _final_left(r) if r["final_inr"] is not None
              else r["target"] is None or r["rg_inr"] == r["want_rg_inr"])
    if r["rg"] != target or not inr_ok:
        return "violation"
    if (r["pay15_applied"] or 0) == r["rg"]:
        return None
    if r["pay15_hold"] is not None:
        return "held"
    if r["pay15_event"] is not None and r["pay15_event"] > (r["last_source"] or 0):
        return "behind"
    return "violation"


def _l4(r) -> bool:
    return (r["found"] and r["payment_status"] == "success" and r["streamers"] == 1 and r["payments"] == 1
            and r["provenances"] == 1 and r["d_streamer"] == r["streamer_id"]
            and r["d_payment"] == r["provider_payment_id"] and r["payment_provider"] == r["provider"]
            and r["payment_account"] == r["account"] and r["d_currency"] == r["currency"]
            and r["g"] == r["d_gross"] and r["g_inr"] == r["d_gross_inr"])


def _l7(r) -> bool:
    if r["final_unfounded"]:
        return False
    if r["provider"] != "stripe" or r["currency"] == "INR":
        return not r.get("fx")
    return bool(r.get("fx")) and (r["fx_minor"], r["fx_inr"], r["fx_rate_id"], r["fx_rate"]) == (
        r["g"], r["g_inr"], r["d_rate_id"], r["d_rate"])


def _l9(r) -> bool:
    """0123: every move is balanced and nothing negative is held; after the newest move a rejected donation keeps nothing
    in its shares and any other holds nothing. An entry posted since (a refund, a final rate) waits for the next walk."""
    for u in ("", "_inr"):
        if r[f"mh{u}"] < 0 or r[f"mh{u}"] + r[f"mc{u}"] + r[f"mt{u}"] + r[f"mp{u}"] != 0:
            return False
        if r["move_is_last"] and r["moderation_status"] == "rejected" and any(
                r[f"{k}{u}"] - r[f"r{k}{u}"] + (r[f"f{k}_inr"] if u else 0) + r[f"m{k}{u}"] for k in ("c", "t", "p", "k")):
            return False
    return True


def _held_funds(rows: tuple) -> dict:
    """The held money on its own line, and the rejected donations that hold none of it."""
    def ids(keep) -> dict:
        found = sorted(r["donation_id"] for r in rows if keep(r))
        return {"count": len(found), "donations": found[:MAX_LISTED]}
    return {"held_inr_paise": sum(r["held_inr_paise"] for r in rows),
            "held": ids(lambda r: r["held_inr_paise"] != 0),
            # rejected after an exported payout included it: nothing moves by itself, the owner decides
            "paid_out_before_rejection": ids(lambda r: r["paid_out"]),
            # rejected, not payable, still in the shares: the walker is off or waits, or it was booked before its start
            "not_moved": ids(lambda r: r["rejected"] and not r["paid_out"] and r["held_inr_paise"] == 0
                             and r["left_inr_paise"] != 0),
            "awaiting_return": ids(lambda r: not r["rejected"] and r["held_inr_paise"] != 0)}


def evaluate(rows: list[dict], unrecognized: int, fx_orphans: tuple = (), settlement_orphans: tuple = (),
             refund_costs: tuple = (), held_funds: tuple = ()) -> dict:
    """The report body from the checker's rows (pure: unit-tested without a database)."""
    found = {k: [] for k in ("L1", "L2", "L3", "L4", "L6", "L7", "L8", "L9")}
    found["L7"].extend(fx_orphans)
    found["L7"].extend(r["donation_id"] for r in refund_costs if r["unfounded"])
    missing = sorted(r["donation_id"] for r in refund_costs if r["missing"])
    found["L8"].extend(settlement_orphans)
    behind, held = [], []
    for r in rows:
        did = str(r["donation_id"])
        if not _l1(r):
            found["L1"].append(did)
        if not _l2(r):
            found["L2"].append(did)
        l3 = _l3(r)
        {"violation": found["L3"], "behind": behind, "held": held}.get(l3, []).append(did)
        if not _l4(r):
            found["L4"].append(did)
        if r["imported"]:
            found["L6"].append(did)
        if not _l7(r):
            found["L7"].append(did)
        if not _l9(r):
            found["L9"].append(did)
    invariants = {k: {"ok": not v, "count": len(v), "donations": sorted(v)[:MAX_LISTED]} for k, v in found.items()}
    invariants["L5"] = {"ok": True, "count": 0, "not_applicable": "no payout instruction exists at L1"}
    return {"checker_version": CHECKER_VERSION, "donations": len(rows),
            "invariants": dict(sorted(invariants.items())),
            "behind": {"unrecognized": unrecognized, "reversal_lag": len(behind),
                       "reversal_lag_donations": sorted(behind)[:MAX_LISTED]},
            "held": {"count": len(held), "donations": sorted(held)[:MAX_LISTED]},
            "held_funds": _held_funds(held_funds),
            "refund_cost_missing": {"count": len(missing), "donations": missing[:MAX_LISTED]},
            "ok": all(v["ok"] for v in invariants.values())}


def with_digest(report: dict) -> dict:
    body = json.dumps(report, sort_keys=True, separators=(",", ":"))
    return {**report, "digest": hashlib.sha256(body.encode()).hexdigest()}


def run(conn: psycopg.Connection) -> dict:
    """One read-only check in one REPEATABLE READ snapshot."""
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        rows = cur.execute(LEDGER_ROWS).fetchall()
        unrecognized = cur.execute(UNRECOGNIZED).fetchone()["count"]
        orphans = tuple(r["donation_id"] for r in cur.execute(FX_ORPHANS).fetchall())
        stale = tuple(r["id"] for r in cur.execute(SETTLEMENT_ORPHANS).fetchall())
        costs = tuple(cur.execute(REFUND_COSTS).fetchall())
        funds = tuple(cur.execute(HELD_FUNDS).fetchall())
    return with_digest(evaluate(rows, unrecognized, orphans, stale, costs, funds))


def main(argv=None) -> int:
    argparse.ArgumentParser(prog="python -m app.ledger.check", description=__doc__.splitlines()[0]).parse_args(argv)
    from app.core.config import get_settings
    params = conninfo_to_dict(get_settings().db_conninfo())
    params.pop("password", None)  # peer authentication as the read-only role: no password is ever sent
    params.update(user=ROLE, application_name="hyperchat-ledger-check")
    with psycopg.connect(make_conninfo(**params)) as conn:
        report = run(conn)
    print(json.dumps(report, sort_keys=True, indent=1))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
