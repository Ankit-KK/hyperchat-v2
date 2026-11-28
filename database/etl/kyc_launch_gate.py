"""Read-only launch gate for the legacy cutover (docs/operations/legacy-cutover.md step 3a; security audit run-5 NV5-1).

Owner decision 2026-11-27: "KYC required at launch". The load leaves kyc_enforcement at its seeded 'draft' row, and
under 'draft' every migrated legacy creator whose owner is its baseline owner passes the donation gate (0023
kyc_donation_decision), including the creators of owners the importer deactivated. So the production API must not
serve requests until enforcement is 'active'. This gate reads the LIVE state and passes only when:

  * kyc_enforcement.state is 'active' (not 'draft', not 'closed');
  * no grace grant exists;
  * no creator is eligible under the live state (kyc_donation_decision(id, <live state>) for every creator).

    python -B -m etl.kyc_launch_gate --dsn "<hyperchat as hyperchat_readonly>" --confirm-database hyperchat

It runs in one read-only transaction, writes nothing and prints counts only. Exit 0 = pass, 1 = fail, 2 = refused.
"""

import argparse
import sys

import psycopg


def gate(conn: psycopg.Connection) -> tuple[bool, list[str]]:
    lines: list[str] = []
    with conn.cursor() as cur:
        cur.execute("SELECT state, generation FROM public.kyc_enforcement")
        state, generation = cur.fetchone()
        cur.execute("SELECT count(*) FROM public.kyc_grace_grants")
        grants = cur.fetchone()[0]
        cur.execute("SELECT COALESCE(public.kyc_donation_decision(id, %s), 'eligible'), count(*) "
                    "FROM public.streamers GROUP BY 1 ORDER BY 1", (state,))
        decisions = dict(cur.fetchall())
    eligible = decisions.get("eligible", 0)
    checks = [("kyc_enforcement is 'active'", state == "active", f"state={state} generation={generation}"),
              ("no grace grant exists", grants == 0, f"grace_grants={grants}"),
              ("no creator takes donations before KYC (live state)", eligible == 0, f"decisions={decisions}")]
    for name, ok, detail in checks:
        lines.append(f"{'PASS' if ok else 'FAIL'}  {name}  ({detail})")
    return all(ok for _, ok, _ in checks), lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -B -m etl.kyc_launch_gate", description=__doc__.splitlines()[0])
    ap.add_argument("--dsn", required=True, help="the target, read-only (hyperchat_readonly)")
    ap.add_argument("--confirm-database", required=True, help="the database name the DSN must connect to")
    args = ap.parse_args(argv)
    with psycopg.connect(args.dsn) as conn:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute("SELECT current_database()")
            db = cur.fetchone()[0]
        if db != args.confirm_database:
            print(f"REFUSED  connected to {db!r}, not {args.confirm_database!r}")
            return 2
        ok, lines = gate(conn)
        conn.rollback()
    print("\n".join(lines))
    print("KYC launch gate: " + ("PASS" if ok else "FAIL (do not start the production API)"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
