"""0122 against the revision before it, on the same data: owner, 2026-12-23: "Preserve [...] all existing Razorpay INR
behaviour." The boundary is the donation's currency AND its gateway.

Everything is stored once, unposted, in a database of the test's own. Then every figure is read twice: with 0122's
functions, and after 0122's own downgrade. Each time one transaction posts, matches, builds and closes a payout, and is
rolled back. The downgrades are committed between the two: the payout lock (0097) refuses a transaction older than 30
seconds, and they take longer with every migration. Nothing is copied or assumed about the earlier texts: they are the
ones the downgrade installs."""

import importlib.util
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import op
from psycopg.types.json import Jsonb

from tests import integration
from tests.agency.test_agency_commission_accrual_db import seed_rate
from tests.agency.test_agency_commission_rates_db import affiliation
from tests.agency.test_agency_portal_db import portal  # noqa: F401 (the fixture)
from tests.integration import fixture_db, requires_db
from tests.migrations_once import migration_files
from tests.payments.safeguard_standin import restore_confirmed
from tests.payments.test_accounting_db import _apply, _evidence
from tests.payments.test_ledger_db import _paid_in, _refund
from tests.payments.test_ledger_fx_settlement_db import _clean_fx, _limit, _rzp_usd  # noqa: F401
from tests.payments.test_ledger_settlement_db import _clean, _line, _ref, _synced, importer  # noqa: F401
from tests.payments.test_ledger_stripe_db import _stripe_paid
from tests.payments.test_payout_batches_db import _creator, confirmed, gate_open  # noqa: F401 (both fixtures: autouse)
from tests.payments.test_reversals_b_db import _monitor_ran
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("own_database", "env", "accounting_active")]
VERSIONS = Path(__file__).resolve().parents[3] / "database/migrations/versions"
# facts of the run, not figures: they differ between any two runs of the same version
VOLATILE = {"id", "as_of", "recorded_at", "posted_at", "computed_at", "txid", "instruction_id"}
# 0155: a row says whether the report gave the fee and the tax; the functions before it know no such fields
REPORTED = {"fee_reported", "tax_reported"}


@pytest.fixture
def own_database(verify_db):
    """A new copy of the migrated database for everything after this fixture; dropped afterwards. The value ends its use:
    the other fixtures clean up in the shared database, as this copy has an older schema by then."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(integration, "TARGET", f"{verify_db}:{integration.target()[1]}")
        _monitor_ran()  # gate_open ran before this, in the shared database
        with restore_confirmed():  # and so did `confirmed`: a confirmation counts for its own database only
            yield patch.undo


def _before_0122(conn) -> None:
    """This transaction: undo every migration from the newest down to 0122, with their own downgrades."""
    # 0124's downgrade refuses while a receipt has the owner's passkey: here they become entries of before it
    checks = conn.execute("SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conname IN "
                          "('ledger_settlement_receipts_actor_check', 'ledger_settlement_receipts_owner_check')").fetchall()
    receipts = "ALTER TABLE public.ledger_settlement_receipts "
    conn.execute(receipts + "DISABLE TRIGGER USER, " + ", ".join(f"DROP CONSTRAINT {name}" for name, _ in checks))
    conn.execute("UPDATE public.ledger_settlement_receipts SET source = 'owner_entry', actor_user_id = NULL, grant_id = NULL")
    conn.execute(receipts + "ENABLE TRIGGER USER, " + ", ".join(
        f"ADD CONSTRAINT {name} {text.removesuffix(' NOT VALID')} NOT VALID" for name, text in checks))
    # 0150's refuses while a confirmation exists: the fixture's is not a fact of the comparison
    confirmations = "public.ledger_payout_restore_confirmations"
    conn.execute(f"ALTER TABLE {confirmations} DISABLE TRIGGER USER")
    conn.execute(f"DELETE FROM {confirmations}")
    # 0156 keeps its tables while a row exists; the rows are other tests' and _synced's, and the rollback returns them
    # and 0157 while a Razorpay listing is recorded: gate_open's
    for table in ("ledger_settlement_sync_switches", "ledger_settlement_sync_config_reports", "razorpay_reconciler_runs"):
        conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER USER")
        conn.execute(f"DELETE FROM public.{table}")
    # on alembic's own `op`, which every file shares: a downgrade may call an earlier file's helper
    with migration_files(), patch.object(op, "execute", lambda sql: conn.execute(str(sql).replace("\\:", ":"))):
        for path in sorted((p for p in VERSIONS.glob("[0-9]*.py") if p.name >= "0122"), reverse=True):
            spec = importlib.util.spec_from_file_location("parity_" + path.stem, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.downgrade()


def _plain(value):
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if k not in VOLATILE}
    return [_plain(v) for v in value] if isinstance(value, (list, tuple)) else value


def _figures(conn, admin: str, creators: dict, paid: dict, rows: list[dict], stripe_rows: list[dict], agency: str,
             settle: set) -> dict:
    """Post, match, reconcile, build, close, and read all of it; the savepoint is rolled back. `settle`: the donations
    whose final rate is asked for (the earlier function knows no limit, so there never the converted ones)."""
    def all_of(sql, *params):
        return [_plain(r[0]) for r in conn.execute(sql, params).fetchall()]

    out: dict = {}
    with conn.transaction(force_rollback=True):
        for name, (did, _, gateway) in paid.items():
            post = f"SELECT public.ledger_post_{'stripe_' if gateway == 'stripe' else ''}donation(%s)"
            out["posted", name] = [all_of(post, did) for _ in range(2)]  # the second changes nothing
            out["commission", name] = [all_of("SELECT public.agency_commission_post(%s)", did) for _ in range(2)]
        all_of("SELECT public.ledger_settlement_rematch(NULL, NULL)")
        all_of("SELECT public.ledger_settlement_reconcile(p, NULL) FROM (VALUES ('razorpay'), ('stripe')) v (p)")
        as_of = conn.execute("SELECT now()").fetchone()[0]
        for name, (did, pid, _) in paid.items():
            out["entries", name] = all_of("SELECT to_jsonb(l) - 'ledger_entry_id' FROM public.ledger_entries l "
                                          "WHERE l.donation_id = %s ORDER BY l.entry_kind, l.component, l.id", did)
            out["accrual", name] = all_of("SELECT to_jsonb(a) - 'ledger_entry_id' - 'created_at' FROM "
                                          "public.agency_commission_accruals a WHERE a.donation_id = %s", did)
            out["reversal", name] = all_of("SELECT to_jsonb(s) FROM public.ledger_reversal_state(%s) s", did)
            out["fx", name] = all_of("SELECT public.ledger_fx_settle(%s)", did) if name in settle else None
            out["match", name] = all_of(
                "SELECT DISTINCT ON (m.line_id) jsonb_build_object('class', m.class, 'expected', m.expected_inr_paise, "
                "'settled', m.settled_inr_paise, 'diff', m.diff_paise, 'donation', m.donation_id) "
                "FROM public.ledger_settlement_matches m JOIN public.ledger_settlement_lines l ON l.id = m.line_id "
                "WHERE l.provider_payment_id = %s ORDER BY m.line_id, m.id DESC", pid)
        for provider, given in (("razorpay", rows), ("stripe", stripe_rows)):
            for row in given:  # one at a time: the preview answers with counts
                out["preview", row["line_ref"]] = all_of(
                    "SELECT public.ledger_settlement_preview(%s, %s, %s, %s)", admin, provider, secrets.token_hex(32),
                    Jsonb([row]))
        out["reconciliation"] = all_of(
            "SELECT DISTINCT ON (r.provider, r.settlement_ref, r.stage) to_jsonb(r) FROM "
            "public.ledger_settlement_reconciliations r ORDER BY r.provider, r.settlement_ref, r.stage, r.id DESC")
        for name, sid in creators.items():
            out["status", name] = sorted(map(str, all_of(
                "SELECT to_jsonb(s) FROM public.ledger_settlement_status(%s, now() + interval '1 minute') s", sid)))
            out["figures", name] = all_of("SELECT to_jsonb(f) FROM public.ledger_payout_figures(%s, %s) f", sid, as_of)
            out["blocks", name] = all_of("SELECT to_jsonb(b) FROM public.payout_blocks_in_force(%s, now()) b "
                                         "ORDER BY b::text", sid)
            out["unsettled", name] = all_of("SELECT to_jsonb(u) FROM public.ledger_fx_unsettled(%s, %s) u", sid, as_of)
            out["summary", name] = all_of("SELECT to_jsonb(s) FROM public.ledger_admin_summary(%s, %s) s", admin, sid)
            listed = all_of("SELECT o_data -> 'entries' FROM public.ledger_admin_entries(%s, %s, NULL, NULL, NULL, 200, 0)",
                            admin, sid)[0]
            assert listed, name  # the read answered
            out["listed", name] = sorted(map(str, listed))
        out["margins"] = all_of("SELECT to_jsonb(m) FROM public.agency_commission_margins(%s) m", agency)
        for name, sid in creators.items():
            out["built", name] = all_of("SELECT o_outcome FROM public.ledger_payout_shadow_build(%s, %s)", sid, as_of)
            out["instruction", name] = all_of("SELECT to_jsonb(i) FROM public.ledger_payout_instructions i "
                                              "WHERE i.streamer_id = %s", sid)
        out["closed"], batch = conn.execute("SELECT o_result, o_batch_id FROM public.ledger_payout_batch_close(%s)",
                                            (as_of,)).fetchone()
        for name, sid in creators.items():
            out["batch", name] = all_of("SELECT jsonb_build_object('amount', l.amount_inr_paise, 'excluded', "
                                        "l.excluded_reason) FROM public.ledger_payout_batch_lines l "
                                        "WHERE l.batch_id = %s AND l.streamer_id = %s", batch, sid)
    return out


def test_rupee_donations_through_razorpay_have_the_figures_of_before_0122_and_the_others_do_not(own_database, importer, portal):  # noqa: F811
    _limit(None)  # and nothing here may settle
    (rupee, _), (clean, _), (foreign, _), (stripe_rupee, _) = _creator(), _creator(), _creator(), _creator()
    aff, partnered = affiliation(portal, "parity-" + secrets.token_hex(3))
    seed_rate(aff, 300, datetime.now(UTC) - timedelta(days=1))
    creators = {"rupee": rupee, "clean": clean, "partnered": partnered, "foreign": foreign, "stripe rupee": stripe_rupee}
    paid: dict = {}
    file_rows, stripe_rows = [], []

    def donate(name: str, sid: str = rupee, *, gross: int = 10000, sync: str | None = None, bank: bool = False,
               **line) -> tuple:
        """One donation of INR 100 and its settlement line: from a file, or read by the sync with status `sync`."""
        did, pid = _paid_in(sid, "100", "100", "INR")
        paid[name] = did, pid, "razorpay"
        row = _line(pid, pid, gross, settlement=_ref("setl_TEST"), utr=_ref("UTRTEST"), fee=200, tax=36, **line)
        if sync:
            _synced([row], status=None if sync == "none" else sync, receipt=bank)
        else:
            file_rows.append(row)
        return did, pid

    donate("file")
    donate("file, another amount", gross=9000)
    donate("file, unknown hold", on_hold=None)
    donate("file, on hold", on_hold=True)
    donate("file, not settled", settled=False)
    donate("sync, bank receipt", sync="processed", bank=True)
    donate("sync, no receipt", sync="processed")
    donate("sync, failed", sync="failed")
    donate("sync, not sent", sync="created")
    donate("sync, no status", sync="none")
    did, pid = donate("refunded in part")
    _refund(did, pid, 4000, [])
    did, pid = donate("refunded in full", sync="failed")
    _refund(did, pid, 10000, [])
    did, pid = donate("held")
    assert _apply(did, None, hold="H-CONFLICT") == "hold"
    did, pid = donate("disputed")
    _evidence(did, pid, "dispute", _ref("disp_"), "open")
    donate("the only one", clean, sync="failed")
    donate("commission", partnered)
    did, pid = donate("commission, refunded in part", partnered)
    _refund(did, pid, 4000, [])
    same = set(paid)

    # next to them, in the same file: what differs is the currency, or the gateway
    did, pid = _rzp_usd(foreign, post=False)
    paid["foreign, Razorpay"] = did, pid, "razorpay"
    file_rows.append(_line(pid, pid, 890740, settlement=file_rows[0]["settlement_ref"], utr=file_rows[0]["utr"]))
    did = _stripe_paid(stripe_rupee, "100", "INR")
    with fixture_db() as conn:
        pid = conn.execute("SELECT provider_payment_id FROM public.donations WHERE id = %s", (did,)).fetchone()[0]
        agency = conn.execute("SELECT agency_id::text FROM public.agency_affiliations WHERE id = %s",
                              (aff,)).fetchone()[0]
    paid["rupee, Stripe"] = did, pid, "stripe"
    stripe_rows.append(_line(pid, pid, 10000, settlement=_ref("po_TEST"), utr=None, settled=None, status="available"))
    assert importer(file_rows)[0]["classes"] == {"unmatched": len(file_rows)}  # stored before anything is posted
    importer(stripe_rows, provider="stripe", fmt="stripe-itemised-1")

    with fixture_db() as conn:
        try:
            assert conn.info.dbname.startswith("hyperchat_verify_")  # never the shared database: this is committed
            conn.execute("SET lock_timeout = '10s'")
            args = importer.uid, creators, paid, file_rows, stripe_rows, agency
            now = _figures(conn, *args, set(paid))
            with conn.transaction():
                _before_0122(conn)
            assert conn.execute("SELECT to_regclass('public.ledger_fx_share_settlements')").fetchone()[0] is None
            args = *args[:3], *([{k: v for k, v in r.items() if k not in REPORTED} for r in rows]
                                for rows in (file_rows, stripe_rows)), agency
            before = _figures(conn, *args, same)
        finally:
            own_database()

    for name in creators:
        for row in now["instruction", name]:  # 0123's own column: no earlier revision has it to compare with
            assert row.pop("donations_recorded") is True, name
            assert row.pop("calculated_at", None) is not None or row["outcome"] == "blocked", name  # 0150's own two
            assert row.pop("reserve_left_inr_paise") in (0, None), name
    refs = {paid[name][1] for name in same}
    compared = {k for k in now if k[0] != "preview" and k[1] in same | {"rupee", "clean", "partnered"} or k[1] in refs
                or k in ("reconciliation", "margins", "closed")}
    assert {k: now[k] for k in compared} == {k: before[k] for k in compared}

    def classes(figures: dict, name: str) -> tuple:
        (match,), (preview,) = figures["match", name], figures.get(("preview", paid[name][1]), [None])
        return match["class"], preview and list(preview["classes"])

    # what they show, not only that it is equal. A failed settlement shows `exact`, as before: preserved, not approved
    assert {name: classes(now, name)[0] for name in same} == {
        **dict.fromkeys(same, "exact"), "file, another amount": "unexplained", "file, on hold": "pending",
        "file, not settled": "pending"}
    assert (now["closed"], now["fx", "file"]) == ("closed", ["out_of_scope"])
    for name in ("refunded in part", "refunded in full", "commission, refunded in part"):
        assert "component_reversal" in {e["entry_kind"] for e in now["entries", name]}, name
    assert now["accrual", "commission"] and now["figures", "rupee"][0]["o_eligible_net"] > 0
    assert now["batch", "clean"] == [{"amount": 8900, "excluded": None}]  # a failed settlement, and paid as before

    # the comparison sees a difference where the rule is meant to differ: foreign, and rupees through Stripe
    for name, creator in (("foreign, Razorpay", "foreign"), ("rupee, Stripe", "stripe rupee")):
        assert classes(before, name) == ("exact", ["exact"]) and classes(now, name) == ("pending", ["pending"])
        assert now["entries", name] == before["entries", name]  # its booking is the same: only its settlement waits
        assert now["figures", creator][0]["o_eligible_net"] == 0
    assert now["fx", "foreign, Razorpay"] == ["awaiting_evidence"]
    assert now["fx", "rupee, Stripe"] == ["awaiting_settlement_record"]
