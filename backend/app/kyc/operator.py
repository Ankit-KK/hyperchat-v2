"""KYC rollout operator tool (KYC PR4, migration 0023). Run ONLY by the operator, with the migration role, after the
approvals in docs/kyc-rollout.md. The API and its database role cannot do any of this.

    HYPERCHAT_MIGRATION_DSN=... HYPERCHAT_KYC_WITNESS_PATH=... python -m app.kyc.operator <command>

  report                      read-only: enforcement state, witness check and the per-creator impact preview
  grant --creator ID --days N --reason TEXT --operator NAME --confirm-database DB
                              one finite grace grant (1..90 days) for an active legacy creator whose owner never had a
                              Didit decision, bound to that owner
  lift-restriction --creator ID --restriction ID --note TEXT --operator NAME --confirm-database DB
                              lift an admin restriction (it never bypasses KYC)
  hold-approved [--creator ID ...] --operator NAME --detail TEXT --confirm-database DB
                              after a restore, before the API starts: one admin restriction for every creator whose
                              owner counts as approved, and for each creator named with --creator; all or none. Prints
                              the restrictions (each needs its own lift) and the creators who still accept donations
                              on grace: exit 3 while there are any (docs/backup-recovery.md).
                              Refused without a witness file, and when identity results exist without a configuration
  activate --operator NAME --authorization REF --confirm-database DB
                              draft -> active: legacy creators then need their owner's KYC or valid grace
  close --operator NAME --authorization REF --confirm-database DB
                              active -> closed: no more grace, every creator needs its owner's KYC; never reopens
  witness-init --operator NAME --confirm-database DB
                              create the witness file from the database's head (only when no witness file exists)
  witness-sync --operator NAME --confirm-database DB
                              record the database's head after a change made elsewhere (etl.kyc_provider_account
                              revoke, migration 0045), only as an extension of the witnessed history
  acknowledge-restore --operator NAME --detail TEXT --confirm-database DB
                              after a restore was reconciled (lost changes re-applied): an audited database change
                              that re-anchors the witness on the database's history

Every change needs --confirm-database (the database's own name) and the witness path; a database inconsistent with its
witness (a restored snapshot) is refused until it is reconciled, except for hold-approved, activate and close, which
only tighten. Exit codes: 0 done, 2 refused, 3 (hold-approved only) done, but check the printed creators at Didit.
"""

import argparse
import json
import os
import sys
import uuid

import psycopg
from psycopg.rows import dict_row

from app.kyc.witness import RANK, KycWitness

_HEAD = ("SELECT e.state, e.generation, e.chain, current_database() AS database, (SELECT ev.chain FROM "
         "public.kyc_enforcement_events ev WHERE ev.generation = %s) AS anchor_chain FROM public.kyc_enforcement e")

HOLD = "Restore hold by "  # with admin_hold and no administrator: how a second run knows its own restrictions
_HELD = ("SELECT r.id::text AS id FROM public.kyc_restrictions r WHERE r.streamer_id = %s AND r.lifted_at IS NULL "
         "AND r.reason = 'admin_hold' AND r.created_by IS NULL AND starts_with(r.note, %s) "
         "ORDER BY r.created_at LIMIT 1")


class _NotHeld(Exception):
    """str() is the reason; raised inside the transaction, so nothing was changed."""


def _connect() -> psycopg.Connection:
    dsn = os.environ["HYPERCHAT_MIGRATION_DSN"].replace("postgresql+psycopg://", "postgresql://", 1)
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row)
    conn.execute("SET ROLE hyperchat_owner")
    return conn


def _refuse(message: str) -> int:
    print(f"Refused: {message}", file=sys.stderr)
    return 2


def _hold_approved(conn: psycopg.Connection, named: list[uuid.UUID], note: str) -> tuple[list[tuple], list[dict]]:
    """([(creator id, slug, restriction id)], [the creators who accept donations without an approval]); all or none."""
    with conn.transaction():
        if conn.execute("SELECT EXISTS (SELECT FROM public.kyc_sessions) AND NOT EXISTS "
                        "(SELECT FROM public.kyc_provider_config) AS lost").fetchone()["lost"]:
            raise _NotHeld("identity results without a Didit configuration: nobody would count as approved; "
                           "set the configuration first")
        rows = {str(r["streamer_id"]): r for r in conn.execute("SELECT * FROM public.kyc_enforcement_preview()")}
        held = []
        for sid in [s for s, r in rows.items() if r["owner_kyc_approved"]] + [str(n) for n in named]:
            if sid in {h[0] for h in held}:
                continue
            row = conn.execute(_HELD, (sid, HOLD)).fetchone() or conn.execute(
                "SELECT public.kyc_restrict_creator(%s, 'admin_hold', %s, NULL)::text AS id", (sid, note)).fetchone()
            if row["id"] is None:
                raise _NotHeld(f"no creator {sid}; nobody was held")
            held.append((sid, rows[sid]["streamer_slug"], row["id"]))
        left = [r for r in conn.execute("SELECT * FROM public.kyc_enforcement_preview()")
                if r["block_when_active"] is None and not r["owner_kyc_approved"]]
    return held, left


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.kyc.operator", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    report = sub.add_parser("report")
    report.add_argument("--json", action="store_true")
    for name in ("grant", "lift-restriction", "hold-approved", "activate", "close", "witness-init", "witness-sync",
                 "acknowledge-restore"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--confirm-database", required=True)
        cmd.add_argument("--operator", required=True)
    for name in ("grant", "lift-restriction"):
        sub.choices[name].add_argument("--creator", required=True)
    sub.choices["grant"].add_argument("--days", type=int, required=True)
    sub.choices["grant"].add_argument("--reason", required=True)
    sub.choices["lift-restriction"].add_argument("--restriction", required=True)
    sub.choices["lift-restriction"].add_argument("--note", required=True)
    sub.choices["hold-approved"].add_argument("--creator", type=uuid.UUID, action="append", default=[])
    sub.choices["hold-approved"].add_argument("--detail", required=True)
    for name in ("activate", "close"):
        sub.choices[name].add_argument("--authorization", required=True, help="the approval reference")
    sub.choices["acknowledge-restore"].add_argument("--detail", required=True)
    args = parser.parse_args(argv)
    witness = KycWitness(os.environ.get("HYPERCHAT_KYC_WITNESS_PATH"))

    with _connect() as conn:
        def head() -> tuple[dict, str | None]:
            row = conn.execute(_HEAD, (witness.anchor_generation(),)).fetchone()
            return row, witness.problem(row["state"], row["generation"], row["anchor_chain"])

        state, problem = head()
        if args.command == "report":
            rows = conn.execute("SELECT * FROM public.kyc_enforcement_preview()").fetchall()
            if args.json:
                print(json.dumps({"enforcement": state, "witness_problem": problem, "creators": rows}, default=str))
            else:
                print(f"database {state['database']}: enforcement {state['state']} (generation {state['generation']}), "
                      f"witness {problem or 'ok'}")
                for r in rows:
                    print(f"{r['streamer_slug']:<32} {r['status']:<9} {r['kyc_track']:<8} now={r['block_now'] or 'ok':<12}"
                          f" active={r['block_when_active'] or 'ok':<12} closed={r['block_when_closed'] or 'ok':<12}"
                          f" kyc={'yes' if r['owner_kyc_approved'] else 'no':<3} grace_until={r['grace_expires_at']}")
            return 0

        if args.confirm_database != state["database"]:
            return _refuse(f"--confirm-database does not name this database ({state['database']})")
        if witness.path is None:
            return _refuse("HYPERCHAT_KYC_WITNESS_PATH is not set (every change must be witnessed)")
        if args.command == "witness-init":
            if witness.seen() is not None:
                return _refuse("a witness file already exists")
            witness.record(state["state"], state["generation"], state["chain"], action="witness_init",
                           operator=args.operator)
            print(f"Witness anchored at generation {state['generation']} ({state['state']}).")
            return 0
        if args.command == "witness-sync":  # never over a mismatch: that is acknowledge-restore
            if problem is not None:
                return _refuse(f"the restore witness reports {problem}; reconcile first")
            last = conn.execute("SELECT action, streamer_id::text AS streamer_id, detail FROM "
                                "public.kyc_enforcement_events WHERE generation = %s",
                                (state["generation"],)).fetchone() or {}
            # name the change, so after a restore the line says what was lost (e.g. which account was revoked)
            witness.record(state["state"], state["generation"], state["chain"], action="witness_sync",
                           operator=args.operator, last_action=last.get("action"),
                           streamer_id=last.get("streamer_id"), detail=last.get("detail"))
            print(f"Witness at generation {state['generation']} ({state['state']}).")
            return 0
        if args.command == "acknowledge-restore":
            seen = witness.seen()
            if problem != "restore_suspected" or seen is None:
                return _refuse("the witness does not show a restore to acknowledge")
            if RANK[state["state"]] < seen["rank"]:
                return _refuse("the database's enforcement state is behind the witness: re-run activate/close first")
            try:
                conn.execute("SELECT public.kyc_acknowledge_restore(%s, %s, %s)",
                             (args.operator, max(seen["generation"], state["generation"]) + 1, args.detail))
            except psycopg.errors.Error as exc:
                return _refuse(exc.diag.message_primary or exc.sqlstate or "database error")
            after, _ = head()
            witness.record(after["state"], after["generation"], after["chain"], action="restore_acknowledged",
                           operator=args.operator)  # the re-anchor: the only line written over a mismatch
            print(f"Restore acknowledged: the witness is anchored at generation {after['generation']}.")
            return 0
        # Activation, closure and the restore hold only tighten the rules, so they may run after a restore (never
        # re-anchoring the witness); everything else waits for the acknowledgement.
        if problem is not None and not (problem == "restore_suspected"
                                        and args.command in ("hold-approved", "activate", "close")):
            return _refuse(f"the restore witness reports {problem}; reconcile first")
        code = 0
        try:
            if args.command == "grant":
                grant = conn.execute("SELECT public.kyc_grant_grace(%s, %s, %s, %s) AS g",
                                     (args.creator, args.days, args.operator, args.reason)).fetchone()["g"]
                result = {"action": "grace_granted", "grant_id": str(grant), "streamer_id": args.creator}
            elif args.command == "lift-restriction":
                outcome = conn.execute("SELECT public.kyc_lift_restriction(%s, %s, %s, %s) AS r",
                                       (args.creator, args.restriction, args.note, args.operator)).fetchone()["r"]
                if outcome != "ok":
                    return _refuse(f"restriction {outcome}")
                result = {"action": "restriction_lifted", "streamer_id": args.creator}
            elif args.command == "hold-approved":
                who, why = args.operator.strip(), args.detail.strip()
                note = f"{HOLD}{who}: {why}"
                if witness.seen() is None:  # created here it would be root's, and the API could not read it
                    return _refuse("the witness file does not exist; create or restore it first (docs/kyc-rollout.md, "
                                   "Server setup)")
                if not who or not why or len(note) > 500:  # kyc_restrictions.note; never cut
                    return _refuse("--operator and --detail are required, together at most "
                                   f"{500 - len(HOLD) - 2} characters")
                held, left = _hold_approved(conn, args.creator, note)
                for sid, slug, restriction in held:
                    print(f"held {slug} creator={sid} restriction={restriction}")
                for r in left:
                    print(f"NOT HELD, on grace: {r['streamer_slug']} creator={r['streamer_id']} owner={r['owner_id']}")
                result = {"action": "approved_creators_held", "creators": len(held)}
                code = 3 if left else 0
            elif args.command == "activate":
                conn.execute("SELECT public.kyc_enforcement_activate(%s, %s)", (args.operator, args.authorization))
                result = {"action": "enforcement_activated"}
            else:
                conn.execute("SELECT public.kyc_enforcement_close(%s, %s)", (args.operator, args.authorization))
                result = {"action": "enforcement_closed"}
        except _NotHeld as exc:
            return _refuse(str(exc))
        except psycopg.errors.Error as exc:
            return _refuse(exc.diag.message_primary or exc.sqlstate or "database error")
        after, after_problem = head()
        if after_problem is None:  # an extension of the witnessed history (always, unless a restore raced this)
            witness.record(after["state"], after["generation"], after["chain"], operator=args.operator, **result)
        print(f"{result['action']}: enforcement {after['state']} (generation {after['generation']}).")
        return code


if __name__ == "__main__":
    sys.exit(main())
