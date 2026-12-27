"""The permanent DEV smoke fixture: one synthetic creator with two credited donations, created ONCE, reused by every run.

Why: credited donations cannot be deleted (0031 donations_credit_delete_guard), and their audit rows in
donation_credit_events outlive any deleted creator. A suite that credits money on a throwaway creator therefore leaves
orphaned credit history (verifier Erratum-1 excluded_bucket_net_credit) or has to switch the guard off. Instead the
suite reads, hides and unhides these two donations, and never credits money of its own.

The fixture (owner decision 2026-12-14; docs/operations/dev-smoke-fixture.md):
  creator    slug SLUG, status 'pending', no owner (user_id NULL), goal active since before its donations
  donations  "Smoke Supporter" 500 INR approved, "Smoke Hidden" 30 INR auto_approved ("hide me", for the hide test);
             paid, inserted through the normal credit writer (0031), no provider ids, never imported
Isolation, each enforced by the database (the self-check refuses any drift):
  * never active, so never listed (app.public.repository VISIBLE) and never in a payout build (0075 creator_not_active):
    'pending' -> 'active' needs an owner who accepted the current legal documents, so an ownerless creator is refused
    for every role (0091 streamers_legal_activation, SQLSTATE HCL01), and a runtime role changes a status only through
    kyc_change_creator_status, which suspends only an active creator (0023). Direct SQL as the schema owner could still
    go round it ('suspended' first): the self-check then refuses the next run;
  * no owner, so no payout account (0090 ledger_payout_account_fingerprint joins payout_accounts on the owner):
    any batch line would be 'account_missing';
  * no provider ids, so the ledger posters answer 'out_of_scope' (0067 / 0083): no ledger entry, no payout candidate;
  * no application (user_signups.streamer_id), so no agency affiliation can reach it;
  * production: the cutover ETL reads only the legacy restore (database/etl/rehearsal.py check_databases).

Usage (on the DEV host, as root, like the suite; the apply needs an explicit owner go):
    python -B tests/e2e/smoke_fixture.py            dry run: creates everything in one transaction, self-checks, ROLLBACK
    python -B tests/e2e/smoke_fixture.py --apply    the same, committed (idempotent: an existing fixture is only checked)
    python -B tests/e2e/smoke_fixture.py --check    the self-check only (read-only)
Exit: 0 ok, 1 self-check problems, 2 refused.
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from app.payments.figures import GOAL_PROGRESS  # noqa: E402

SLUG = "smokefixture-dev"  # never a run tag's form (smoke_policy.SUITE_TAG / AUTH_TAG): no cleanup can select it
NAME = "Smoke fixture (DEV test creator, never paid)"
GOAL = ("Smoke fixture goal", 1000)
# (order id suffix, donor, amount INR, moderation status, message)
DONATIONS = (("500", "Smoke Supporter", 500, "approved", "Synthetic smoke message"),
             ("30", "Smoke Hidden", 30, "auto_approved", "hide me"))
SUPPORTER, HIDDEN = (d[1] for d in DONATIONS)
# tables that must never name the fixture or its donations (evidence_columns)
EVIDENCE = r"ledger|payout|kyc_|agency|invoice|settlement|partner|integrity|reversal|recovery|stripe_"


class Refused(Exception):
    """The fixture exists in a shape this script did not make: nothing is changed."""


def order_id(slug: str, suffix: str) -> str:
    return f"{slug}-{suffix}"


def creator_id(conn, slug: str = SLUG) -> str | None:
    row = conn.execute("SELECT id::text FROM public.streamers WHERE streamer_slug = %s", (slug,)).fetchone()
    return row[0] if row else None


def donation_ids(conn, slug: str = SLUG) -> dict[str, str]:
    """donor name -> donation id of the fixture's donations (by exact order id)."""
    rows = conn.execute("SELECT donor_name, id::text FROM public.donations WHERE order_id = ANY(%s)",
                        ([order_id(slug, d[0]) for d in DONATIONS],)).fetchall()
    return dict(rows)


def create(owner, slug: str = SLUG) -> list[str]:
    """Create the fixture in the CURRENT transaction of `owner` (hyperchat_owner); the caller commits or rolls back.
    Idempotent: a complete fixture is left as it is. A partial or foreign one raises Refused (never repaired)."""
    sid = creator_id(owner, slug)
    if sid is not None:
        have = donation_ids(owner, slug)
        if set(have) != {d[1] for d in DONATIONS}:
            raise Refused(f"creator {slug} exists without exactly its two fixture donations; nothing changed")
        return [f"fixture {slug} already present ({sid}); nothing changed"]
    if owner.execute("SELECT count(*) FROM public.donations WHERE order_id LIKE %s",
                     (slug + "-%",)).fetchone()[0]:
        raise Refused("donations with the fixture's order ids exist without the creator; nothing changed")
    # the goal window opens before the donations, so goal progress counts both (figures.GOAL_PROGRESS)
    sid = owner.execute(
        "INSERT INTO public.streamers (streamer_slug, streamer_name, status, user_id, goal_is_active, goal_name, "
        "goal_target_amount, goal_activated_at) VALUES (%s, %s, 'pending', NULL, true, %s, %s, "
        "now() - interval '1 minute') RETURNING id::text", (slug, NAME, *GOAL)).fetchone()[0]
    done = [f"creator {slug} {sid}: pending, no owner, goal active"]
    for suffix, donor, amount, moderation, message in DONATIONS:
        # the 0031 credit writer (BEFORE INSERT, every role) credits it and appends its donation_credit_events row
        did = owner.execute(
            "INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
            "payment_status, moderation_status, message, message_visible) VALUES (%s, %s, %s, %s, 'INR', %s, "
            "'success', %s, %s, true) RETURNING id::text",
            (sid, order_id(slug, suffix), donor, amount, amount, moderation, message)).fetchone()[0]
        done.append(f"donation {donor} {amount} INR {moderation} {did}")
        if moderation == "approved":  # as a dashboard approval does (Phase 8): the worker renders its (silent) audio
            job = owner.execute("SELECT public.job_enqueue('donation_audio', %s, %s::jsonb, 0)::text",
                                (did, f'{{"donation_id": "{did}"}}')).fetchone()[0]
            done.append(f"donation_audio job {job}")
    return done


def evidence_columns(conn) -> list[tuple[str, str]]:
    """(table, column) of every evidence table keyed by a creator or a donation. Found by column name, not by foreign
    key: several ledger and agency tables keep the id without one, so the evidence outlives the row."""
    return conn.execute(
        "SELECT t.relname, a.attname FROM pg_class t JOIN pg_namespace ns ON ns.oid = t.relnamespace "
        "JOIN pg_attribute a ON a.attrelid = t.oid AND NOT a.attisdropped "
        "WHERE ns.nspname = 'public' AND t.relkind IN ('r', 'p') AND a.attname IN ('streamer_id', 'donation_id') "
        "AND t.relname ~ %s ORDER BY 1, 2", (EVIDENCE,)).fetchall()


def problems(conn, slug: str = SLUG) -> list[str]:
    """Why the fixture is not in the exact state every run needs (empty: it is). Read-only; `conn` must be able to
    read the evidence tables (the owner)."""
    row = conn.execute("SELECT id::text, status, user_id, goal_is_active, goal_activated_at FROM public.streamers "
                       "WHERE streamer_slug = %s", (slug,)).fetchone()
    if row is None:
        return [f"fixture creator {slug} is missing (create it once: tests/e2e/smoke_fixture.py --apply)"]
    sid, status, owner_id, goal_on, goal_at = row
    out = []
    if status != "pending":
        out.append(f"fixture status is {status!r}, must be 'pending' (never listed, never in a payout build)")
    if owner_id is not None:
        out.append("fixture has an owner: it must stay ownerless (no payout account, no activation)")
    if not goal_on or goal_at is None:
        out.append("fixture goal is not active")
    (n,) = conn.execute("SELECT count(*) FROM public.users WHERE streamer_id = %s", (sid,)).fetchone()
    if n:
        out.append(f"{n} account(s) are linked to the fixture")
    (n,) = conn.execute("SELECT count(*) FROM public.user_signups WHERE streamer_id = %s", (sid,)).fetchone()
    if n:
        out.append(f"{n} application(s) point at the fixture (agency affiliation path)")
    rows = conn.execute(
        "SELECT order_id, donor_name, amount_inr, payment_status, moderation_status, message_visible, credited_inr, "
        "provider_order_id, COALESCE(provider_payment_id, ''), legacy_source_table FROM public.donations "
        "WHERE streamer_id = %s ORDER BY order_id", (sid,)).fetchall()
    want = {order_id(slug, s): (donor, amount, mod) for s, donor, amount, mod, _ in DONATIONS}
    if sorted(r[0] for r in rows) != sorted(want):
        out.append(f"fixture donations are {sorted(r[0] for r in rows)}, expected exactly {sorted(want)}")
    for oid, donor, amount, paid, mod, visible, credited, p_order, p_pay, legacy in rows:
        if oid not in want:
            continue
        w_donor, w_amount, w_mod = want[oid]
        if (donor, float(amount), paid, mod) != (w_donor, float(w_amount), "success", w_mod):
            out.append(f"{oid}: {donor} {amount} {paid} {mod}, expected {w_donor} {w_amount} success {w_mod}")
        if visible is not True:
            out.append(f"{oid}: message hidden (an interrupted hide test? unhide it through the dashboard API)")
        if float(credited) != float(w_amount):
            out.append(f"{oid}: credited {credited}, expected {w_amount}")
        if p_order is not None or p_pay or legacy is not None:
            out.append(f"{oid}: has provider ids or an import source (the ledger posters must answer out_of_scope)")
    (net,) = conn.execute("SELECT COALESCE(sum(delta_inr), 0) FROM public.donation_credit_events WHERE streamer_id = %s",
                          (sid,)).fetchone()
    (totals,) = conn.execute("SELECT COALESCE(sum(total_amount), 0) FROM public.streamer_donator_totals "
                             "WHERE streamer_id = %s", (sid,)).fetchone()
    expect = float(sum(d[2] for d in DONATIONS))
    if (float(net), float(totals)) != (expect, expect):
        out.append(f"fixture credit history {net} / donor totals {totals}, expected {expect} each")
    if goal_at is not None:
        (progress,) = conn.execute(GOAL_PROGRESS, (sid, goal_at)).fetchone()
        if float(progress) != expect:
            out.append(f"fixture goal progress {progress}, expected {expect}")
    for table, col in evidence_columns(conn):
        mine = ("= %s" if col == "streamer_id"
                else "IN (SELECT d.id::text FROM public.donations d WHERE d.streamer_id::text = %s)")
        (n,) = conn.execute(f'SELECT count(*) FROM public."{table}" e WHERE e."{col}"::text {mine}', (sid,)).fetchone()
        if n:
            out.append(f"{n} row(s) of {table} name the fixture by {col} (payout, ledger, KYC, agency or payment evidence)")
    return out


class _Undo(Exception):
    """Rolls the dry run (or a failed self-check) back."""


def run(owner, apply: bool, slug: str = SLUG) -> tuple[list[str], list[str]]:
    """Create (create), self-check (problems) in ONE transaction of `owner` (autocommit connection); commit only when
    `apply` and the self-check is clean, otherwise roll everything back. Returns (lines, problems)."""
    lines: list[str] = []
    found: list[str] = []
    try:
        with owner.transaction():
            lines += create(owner, slug)
            found += problems(owner, slug)
            if not apply or found:
                raise _Undo
    except _Undo:
        lines.append("ROLLED BACK (dry run)" if not found else "ROLLED BACK: the self-check failed")
    else:
        lines.append("COMMITTED")
    return lines, found


def _connect():
    import psycopg  # noqa: PLC0415 - only the CLI connects
    name, port = os.environ.get("HYPERCHAT_SMOKE_DB", "hyperchat_dev:5433").split(":")
    if name != "hyperchat_dev":
        raise Refused(f"the fixture lives only in hyperchat_dev, not {name!r}")
    conn = psycopg.connect(f"host=/var/run/postgresql port={port} dbname={name} user=hyperchat_migrator",
                           autocommit=True)
    conn.execute("SET ROLE hyperchat_owner")
    if conn.execute("SELECT current_database()").fetchone()[0] != name:
        raise Refused("connected to an unexpected database")
    return conn


def main(argv: list[str]) -> int:
    if argv not in ([], ["--apply"], ["--check"]):
        print("usage: smoke_fixture.py [--apply | --check]", file=sys.stderr)
        return 2
    try:
        with _connect() as conn:
            lines, found = ([], problems(conn)) if argv == ["--check"] else run(conn, apply=argv == ["--apply"])
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    for line in lines:
        print(line)
    for p in found:
        print(f"PROBLEM: {p}")
    print("self-check: " + ("ok" if not found else f"{len(found)} problem(s)"))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
