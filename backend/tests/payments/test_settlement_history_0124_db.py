"""Migration 0124 on settlement records written before it (docs/ledger-settlements.md).

Each test makes a database of its own, writes the history with the functions of the revision it belongs to (0121: before the
final shares; 0123: just before the owner's passkey), upgrades to 0124 and compares. The revisions and the calls are written
out here and never follow the newest migration. Every row is invented (TEST-ONLY)."""

import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.backup import restore_check
from app.backup.sets import BackupSet
from app.payments import verify
from tests import integration
from tests.integration import PG_HOST, db, fixture_db, requires_db, set_accounting, target
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_fx_settlement_db import _alerts, _rzp_usd
from tests.payments.test_ledger_settlement_db import (_asking_instead, _inr_donation, _line as _line_now, _matches,
                                                      _receipt_rows, _recon, _state, _synced)
from tests.payments.test_ledger_payout_db import _build, _now
from tests.payments.test_payout_batches_db import _close, _creator as _payee, _earn, _lines as _payout_lines, _voided, \
    record_approver
from tests.payments.test_reversals_b_db import _monitor_ran
from tests.payments.test_verify_db import MAX_SECONDS, pre_a5c
from tests.stepup.test_stepup_db import enrolled, grant, make_verifier

pytestmark = [requires_db, pytest.mark.usefixtures("env")]
DATABASE = Path(__file__).resolve().parents[3] / "database"
WHEN = "2026-11-20T10:00:00Z"
RECEIVED = date(2026, 11, 23)
NET = 9764  # 100.00 INR less 2.00 fee and 0.36 tax
NEW_TABLES = {"ledger_settlement_transfers", "ledger_settlement_transfer_payouts", "ledger_settlement_transfer_retentions",
              "ledger_settlement_retention_classes", "ledger_settlement_documents", "ledger_settlement_transfer_deductions"}

# a line's newest state: (settled, on hold, who reported it)
RELEASED_FILE, HELD_FILE, UNKNOWN_FILE = (True, False, "file"), (True, True, "file"), (True, None, "file")
RELEASED_API, HELD_API = (True, False, "razorpay_api"), (True, True, "razorpay_api")
# line: (state and class before and after the upgrade; the preview's class when a file says "released", at 0123 and at
#        0124; the same when it says "held", at 0124; the state after the owner's first import of "released")
CASES = {
    # only files reported these settlements: they still follow the newest file
    "plain": (RELEASED_FILE, "exact", "exact", "exact", "pending", RELEASED_FILE),
    "heldfile": (HELD_FILE, "pending", "exact", "exact", "pending", RELEASED_FILE),
    "unknown": (UNKNOWN_FILE, "exact", "exact", "exact", "pending", RELEASED_FILE),
    "empty": (None, "pending", "exact", "exact", "pending", RELEASED_FILE),
    "liftfile": (RELEASED_FILE, "exact", "exact", "exact", "pending", RELEASED_FILE),
    "twinA": (RELEASED_FILE, "exact", "exact", "exact", "pending", RELEASED_FILE),
    "twinB": (RELEASED_FILE, "exact", "exact", "exact", "pending", RELEASED_FILE),
    "unexplained": (RELEASED_FILE, "unexplained", "unexplained", "unexplained", "pending", RELEASED_FILE),
    "unmatched": (RELEASED_FILE, "unmatched", "unmatched", "unmatched", "unmatched", RELEASED_FILE),
    "usd": (RELEASED_FILE, "pending", "pending", "pending", "pending", RELEASED_FILE),
    "refused": (HELD_FILE, "pending", "exact", "exact", "pending", RELEASED_FILE),  # its API read was not accepted
    # the API has read these: what is stored decides, whoever stored it
    "filethenapi": (HELD_API, "pending", "exact", "pending", "pending", HELD_API),
    "apiheld": (HELD_API, "pending", "exact", "pending", "pending", HELD_API),
    "apireleased": (RELEASED_API, "exact", "exact", "exact", "exact", RELEASED_API),
    "lifted": (RELEASED_FILE, "exact", "exact", "exact", "exact", RELEASED_FILE),
    "heldbyfile": (HELD_FILE, "pending", "exact", "pending", "pending", HELD_FILE),
    "agreed": (RELEASED_FILE, "exact", "exact", "exact", "exact", RELEASED_FILE),
    "splitA": (RELEASED_API, "exact", "exact", "exact", "exact", RELEASED_API),
    "splitB": (HELD_FILE, "pending", "exact", "pending", "pending", HELD_FILE),  # only a file knows this line
    "mismatch": (RELEASED_API, "exact", "exact", "exact", "exact", RELEASED_API),
    "usdapi": (RELEASED_API, "fx_difference", "fx_difference", "fx_difference", "fx_difference", RELEASED_API),
    # held by the API, then released by a file
    "usdlift": (RELEASED_FILE, "fx_difference", "fx_difference", "fx_difference", "fx_difference", RELEASED_FILE),
}
# settlement: (class, provider net, receipt total, difference) of its newest reconciliation
RECONCILED = {
    "plain": ("matched", NET, NET, 0), "twinA": ("matched", NET, NET, 0), "twinB": ("matched", NET, NET, 0),
    "heldfile": ("matched", NET, NET, 0),  # corrected from 90.00
    "liftfile": ("matched", NET, NET, 0),  # from a bank statement
    "apiheld": ("matched", NET, NET, 0),  # its receipt came before the settlement
    "unknown": ("late", NET, None, None),  # its receipt was withdrawn
    "empty": ("no_receipt", NET, None, None),  # no date: counted from its import
    "mixed": ("late", 5664, None, None),  # 97.64 less a refund of 40.00 and an adjustment of 1.00
    "usd": ("late", 889140, None, None), "usdapi": ("late", 889140, None, None),
    "usdlift": ("matched", 889140, 889140, 0),  # 8,915.00 less 20.00 fee and 3.60 tax
    "filethenapi": ("late", NET, None, None), "split": ("late", 2 * NET, None, None),
}
RUPEE = ("plain", "heldfile", "unknown", "empty", "liftfile", "twinA", "twinB", "unexplained", "refused", "filethenapi",
         "apiheld", "apireleased", "lifted", "heldbyfile", "agreed", "splitA", "splitB", "mismatch", "mixed", "first")


# ── a database at an older revision ─────────────────────────────────────────────

@pytest.fixture
def old_db():
    """A new, empty database at 0121. `old_db(revision)` migrates it by name and gives the seconds it took;
    `old_db(revision, down=True)` the finished process of a downgrade. db() and fixture_db() open it meanwhile."""
    admin = os.environ.get("HYPERCHAT_TEST_VERIFY_ADMIN", "")
    if not admin:
        pytest.skip("HYPERCHAT_TEST_VERIFY_ADMIN not set")
    name, port = f"hc_history_{secrets.token_hex(5)}", target()[1]

    def migrate(revision: str, *, down: bool = False):
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-m", "alembic", "downgrade" if down else "upgrade", revision], cwd=DATABASE,
                              text=True, capture_output=True, env={**os.environ, "HYPERCHAT_MIGRATION_DSN":
                              f"postgresql+psycopg://hyperchat_migrator@/{name}?host={PG_HOST}&port={port}"})
        if down:
            return done
        assert done.returncode == 0, done.stderr[-1500:]
        return time.monotonic() - started

    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}" OWNER hyperchat_owner')
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(integration, "TARGET", f"{name}:{port}")
            migrate("0121")
            set_accounting("active", "apply")
            yield migrate
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _version() -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]


# ── the calls of each revision ──────────────────────────────────────────────────

def _administrator(name: str) -> tuple:
    return enrolled(make_verifier(), f"{name}-{secrets.token_hex(4)}")


def _with_passkey(who: tuple, action: str, purpose: str, params: dict, call, unlimited: bool = False):
    uid, sid, auth = who
    g = grant(make_verifier(), uid, sid, auth, {"action": action, "target": purpose, "params": params})
    with db() as conn, conn.transaction():
        if unlimited:
            conn.execute("SET LOCAL statement_timeout = 0")
        conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                     (g["grant_id"], uid, sid, g["action"], g["target"], g["params_hash"]))
        return call(conn)


class _Answer(dict):
    """The import's answer. A value it does not hold fails with the whole answer, so that a refusal names itself."""

    def __missing__(self, key):
        raise AssertionError(f"no {key} in the import's answer: {dict(self)}")


def _import(who: tuple, rows: list[dict], *, provider: str = "razorpay", unit_signed: bool, sha: str | None = None,
            unlimited: bool = False) -> dict:
    """Before 0124 (unit_signed=False) the passkey names three values, since then the unit of the amounts too."""
    sha = sha or secrets.token_hex(32)
    params = {"provider": provider, "rows": str(len(rows)), "sha256": sha, **({"amount_unit": "minor"} if unit_signed else {})}
    return _with_passkey(who, "ledger.settlement.import", f"settlement-file:{sha}", params, lambda conn: _Answer(conn.execute(
        "SELECT public.ledger_settlement_import(%s, 'TEST-ONLY-history.csv', %s, 1000, %s, 'minor', %s)",
        (provider, sha, f"{provider}-recon-1", Jsonb(rows))).fetchone()[0]), unlimited)


def _old_receipt(settlement: str | None, reference: str | None, amount: int, *, supersedes: int | None = None,
                 provider: str = "razorpay", stage: str = "bank_credit", currency: str = "INR") -> int:
    """The database owner's own entry, ten values and no passkey."""
    with fixture_db() as conn:
        done = conn.execute("SELECT public.ledger_settlement_receipt_record(%s, %s, %s, %s, %s, %s, %s, NULL, NULL, %s)",
                            (provider, stage, settlement, reference, currency, amount, RECEIVED, supersedes)).fetchone()[0]
    assert done["result"] == "recorded", done
    return done["receipt_id"]


def _receipt(who: tuple | None, settlement: str | None, reference: str | None, amount: int, *,
             supersedes: int | None = None) -> dict:
    """0124: eleven values, the last one the documents, each named by the passkey. who=None: without a passkey."""
    papers = [] if amount == 0 else [{"kind": "bank_receipt", "sha256": secrets.token_hex(32), "name": "TEST-ONLY.pdf"}]
    papers_sha = hashlib.sha256("\n".join(["documents-1", *(f"{d['kind']}|{d['sha256']}|{d['name']}" for d in papers)]
                                          ).encode()).hexdigest() if papers else None

    def call(conn):
        return conn.execute("SELECT public.ledger_settlement_receipt_record('razorpay', 'bank_credit', %s, %s, 'INR', %s, %s, "
                            "NULL, NULL, %s, %s)", (settlement, reference, amount, RECEIVED, supersedes, Jsonb(papers))
                            ).fetchone()[0]
    if who is None:
        with db() as conn, conn.transaction():
            return call(conn)
    purpose = f"settlement-receipt:{papers_sha}" if papers else f"settlement-receipt-withdraw:{supersedes}"
    return _with_passkey(who, "ledger.settlement.receipt", purpose, {
        "provider": "razorpay", "stage": "bank_credit", "settlement_ref": settlement, "reference": reference,
        "currency": "INR", "amount_minor": amount, "received_on": RECEIVED.isoformat(), "bank_last4": None, "note": None,
        "supersedes": supersedes, "documents_sha256": papers_sha}, call)


def _class(who: tuple, row: dict) -> str:
    """The class the import preview gives this one row."""
    with db() as conn:
        shown = conn.execute("SELECT public.ledger_settlement_preview(%s, 'razorpay', %s, %s)",
                             (who[0], secrets.token_hex(32), Jsonb([row]))).fetchone()[0]
    assert shown["result"] == "preview" and shown["conflicts"] == 0, shown
    (name,) = shown["classes"]
    return name


# ── the history ─────────────────────────────────────────────────────────────────

def _line(*args, **kw) -> dict:
    """A row as 0121 to 0124 know it: without the two fields 0155 adds."""
    return {k: v for k, v in _line_now(*args, **kw).items() if k not in ("fee_reported", "tax_reported")}


def _row(name: str, pid: str | None, gross: int = 10000, *, of: str | None = None, **kw) -> dict:
    return _line(f"line_{name}", pid, gross, settlement=f"setl_HIST{of or name}", utr=f"UTRHIST{of or name}",
                 **{"fee": 200, "tax": 36, "when": WHEN, **kw})


def _released(row: dict) -> dict:
    return {**row, "settled": True, "on_hold": False, "settled_at": WHEN}


def _held(row: dict) -> dict:
    return {**row, "settled": True, "on_hold": True, "settled_at": WHEN}


class History:
    """What 0121 and 0123 could store. `rows`: each line of CASES as it was first reported."""

    def __init__(self, migrate):
        self.sid, self.usd_sid, self.usdapi_sid, self.usdlift_sid = _creator(), _creator(), _creator(), _creator()
        pid = {name: _inr_donation(self.sid)[1] for name in RUPEE}
        self.usd, pid["usd"] = _rzp_usd(self.usd_sid)
        self.usdapi, pid["usdapi"] = _rzp_usd(self.usdapi_sid)
        self.usdlift, pid["usdlift"] = _rzp_usd(self.usdlift_sid)
        self.rows = {name: _row(name, pid.get(name, "pay_HISTnobody")) for name in CASES}
        self.rows["unexplained"] = _row("unexplained", pid["unexplained"], 7000)
        for name in ("usd", "usdapi", "usdlift"):
            self.rows[name] = _row(name, pid[name], 891500, fee=2000, tax=360)
        for name in ("splitA", "splitB"):
            self.rows[name] = _row(name, pid[name], of="split")
        self.rows["empty"] = {**self.rows["empty"], "occurred_at": None, "settled": None, "on_hold": None, "settled_at": None}
        self.first = _row("first", pid["first"])  # its settlement is not known before the upgrade
        self.stripe = _line("line_stripeapi", "pi_HISTnobody", 10000, settlement="po_HISTAPI", currency="USD", fee=300,
                            utr=None, settled=None, on_hold=None, status="pending", when=WHEN)
        self.clerk, self.owner = _administrator("clerk"), _administrator("owner")
        record_approver(self.clerk[0])  # an earlier recorded owner; the newest row counts
        record_approver(self.owner[0])
        self._at_0121(pid["mixed"])
        migrate("0123")
        self._at_0123()
        with fixture_db() as conn:
            self.as_of = conn.execute("SELECT clock_timestamp()").fetchone()[0]

    def _at_0121(self, mixed: str) -> None:
        r = self.rows
        self.sha = secrets.token_hex(32)
        first = _import(self.clerk, [
            r["plain"], _held(r["heldfile"]), {**r["unknown"], "on_hold": None}, r["empty"], _held(r["liftfile"]), r["twinA"],
            r["twinB"], r["filethenapi"], r["agreed"], _held(r["refused"]), r["unexplained"], r["unmatched"], r["usd"],
            _row("mixed", mixed), _row("mixedrefund", mixed, -4000, of="mixed", kind="refund", fee=0, tax=0),
            _row("mixedadjustment", None, -100, of="mixed", kind="adjustment", fee=0, tax=0)], unit_signed=False, sha=self.sha)
        assert (first["result"], first["lines_new"], first["classes"]) == ("imported", 16, {
            "exact": 7, "pending": 4, "unexplained": 1, "unmatched": 1, "fx_difference": 1, "not_compared": 2}), first
        self.batch = first["batch_id"]
        assert _import(self.clerk, [r["liftfile"]], unit_signed=False)["classes"] == {"exact": 1}
        assert _import(self.clerk, [_line("line_stripe", "pi_HISTnobody", 10000, settlement="po_HIST", currency="USD", fee=300,
                                          utr=None, settled=None, on_hold=None, status="available", when=WHEN)],
                       provider="stripe", unit_signed=False)["classes"] == {"unmatched": 1}
        with fixture_db() as conn:  # 0098: a final rate from the file alone, before a bank receipt was asked for
            assert conn.execute("SELECT public.ledger_fx_settle(%s)", (self.usd,)).fetchone()[0] == "settled"
        _old_receipt("setl_HISTplain", "UTRPLAIN", NET)
        self.twins = [_old_receipt("setl_HISTtwinA", "UTRTWIN", NET), _old_receipt("setl_HISTtwinB", "utrtwin", NET)]
        short = _old_receipt("setl_HISTheldfile", "UTRSHORT", 9000)
        _old_receipt("setl_HISTheldfile", "UTRSHORT", NET, supersedes=short)
        gone = _old_receipt("setl_HISTunknown", "UTRBACK", NET)
        _old_receipt("setl_HISTunknown", None, 0, supersedes=gone)
        self.orphan = _old_receipt(None, None, 500)
        _old_receipt("setl_HISTapiheld", "UTREARLY", NET)  # no such settlement yet
        _old_receipt("po_HIST", "UTRFIRST", 9700, provider="stripe", stage="partner_received", currency="USD")
        with fixture_db() as conn:
            self.statement = conn.execute(
                "INSERT INTO public.ledger_settlement_receipts (provider, stage, settlement_ref, reference, currency, "
                "amount_minor, received_on, source) VALUES ('razorpay', 'bank_credit', 'setl_HISTliftfile', 'STATEMENT1', "
                "'INR', %s, %s, 'statement_import') RETURNING id", (NET, RECEIVED)).fetchone()[0]
            conn.execute("SELECT public.ledger_settlement_reconcile('razorpay', 'setl_HISTliftfile')")
        self._payout()

    def _payout(self) -> None:
        """A payout batch built before 0123: one creator in it, one left out because no payout account is known."""
        (self.paid, _), (self.unpaid, _) = _payee(), _payee(None)
        for sid in (self.paid, self.unpaid):
            _earn(sid)  # 100.00 INR
        _monitor_ran()  # the payout gate stays open for 15 minutes, longer than these tests take
        as_of = _now()
        assert [_build(sid, as_of)[0] for sid in (self.paid, self.unpaid)] == ["instructed"] * 2
        result, self.payout = _close(as_of)
        assert result == "closed" and self._payout_problem() is None  # at 0121 it could be approved

    def _payout_problem(self) -> str | None:
        with fixture_db() as conn:
            return conn.execute("SELECT public.ledger_payout_batch_problem(%s, 'approve')", (self.payout,)).fetchone()[0]

    def _at_0123(self) -> None:
        r = self.rows
        for row in (_held(r["filethenapi"]), _held(r["apiheld"]), r["apireleased"], _held(r["lifted"]), r["heldbyfile"],
                    r["agreed"], r["splitA"], r["usdapi"], _held(r["usdlift"])):
            assert _synced([row], receipt=False)["result"] == "applied"
        assert _synced([self.stripe], provider="stripe", status="paid", receipt=False)["result"] == "applied"
        assert _synced([r["mismatch"]], reported=1, receipt=False)["discrepancies_new"] == 1
        changed = {**r["refused"], "gross_minor": 12000, "net_minor": 11764}
        assert _synced([changed], receipt=False)["result"] == "conflict"
        assert _matches("line_usdlift")[-1][0] == "pending"
        third = _import(self.clerk, [r["lifted"], _held(r["heldbyfile"]), _held(r["splitB"]), r["usdlift"]], unit_signed=False)
        assert third["classes"] == {"exact": 1, "pending": 2, "fx_difference": 1}, third
        _old_receipt("setl_HISTusdlift", "UTRUSDLIFT", 889140)


def _rows() -> dict[str, list[str]]:
    """Every row of every table, without the two columns 0124 adds to a receipt; these are empty on each old one."""
    with fixture_db() as conn:
        return _rows_of(conn)


def _rows_of(conn) -> dict[str, list[str]]:
    out = {}
    for (table,) in conn.execute("SELECT tablename::text FROM pg_tables WHERE schemaname = 'public' AND tablename <> "
                                 "'alembic_version'").fetchall():
        rows = [r[0] for r in conn.execute(f'SELECT to_jsonb(t) FROM public."{table}" t').fetchall()]
        if table == "ledger_settlement_receipts":
            for row in rows:
                if row["source"] != "owner_passkey":
                    assert row.pop("actor_user_id", None) is None and row.pop("grant_id", None) is None
        out[table] = sorted(json.dumps(row, sort_keys=True) for row in rows)
    return out


def _reads(h: History) -> dict:
    """What the lists, figures, holds and blocks answer about the history."""
    out = {}
    with fixture_db() as conn:
        def read(name: str, sql: str, *params) -> None:
            out[name] = [r[0] for r in conn.execute(f"SELECT to_jsonb(q) FROM ({sql}) q", params).fetchall()]

        for provider in ("razorpay", "stripe"):
            for only_open in (False, True):
                read(f"reconciliations {provider} {only_open}",
                     "SELECT * FROM public.ledger_settlement_reconciliations_list(%s, %s)", provider, only_open)
            read(f"discrepancies {provider}", "SELECT * FROM public.ledger_settlement_discrepancies_list(%s)", provider)
        read("batches", "SELECT * FROM public.ledger_settlement_batches_list()")
        read("receipts", "SELECT * FROM public.ledger_settlement_receipts_list()")
        for row in out["receipts"]:
            assert row.pop("o_documents", []) == []
        for name, sid in (("rupee", h.sid), ("usd", h.usd_sid), ("usdapi", h.usdapi_sid), ("usdlift", h.usdlift_sid),
                          ("paid", h.paid), ("unpaid", h.unpaid)):
            read(f"figures {name}", "SELECT * FROM public.ledger_payout_figures(%s, %s)", sid, h.as_of)
            read(f"status {name}", "SELECT * FROM public.ledger_settlement_status(%s, %s) ORDER BY 1", sid, h.as_of)
            read(f"holds {name}", "SELECT * FROM public.ledger_fx_account_holds(%s) ORDER BY 1", sid)
            read(f"blocks {name}", "SELECT b.scope, b.donation_id, b.reason, b.detail FROM "  # `since` of a gate is now
                 "public.payout_blocks_in_force(%s, %s) b ORDER BY 1, 2, 3, 4", sid, h.as_of)
    return out


def _check_history(h: History) -> None:
    """The fixed values: the same at 0123 and at 0124."""
    for name, (state, matched, *_) in CASES.items():
        assert (_state(f"line_{name}"), _matches(f"line_{name}")[-1][0]) == (state, matched), name
    assert [m[0] for m in _matches("line_usd")] == ["fx_difference", "pending"]
    assert [m[0] for m in _matches("line_usdlift")] == ["pending", "fx_difference"]
    for name, expected in RECONCILED.items():
        assert _recon("razorpay", f"setl_HIST{name}") == [("bank_credit", *expected)], name
    assert _state("line_stripeapi") == (None, None, "stripe_api")
    assert _recon("stripe", "po_HIST") == [("partner_received", "matched", 9700, 9700, 0)]
    assert _receipt_rows("setl_HISTapiheld") == [("accounted", NET), ("unexpected_receipt", NET)]
    reads = _reads(h)
    assert {(d["o_settlement_ref"], d["o_code"]) for d in reads["discrepancies razorpay"]} == {
        ("setl_HISTrefused", "line_conflict"), ("setl_HISTmismatch", "total_mismatch")}
    assert len(reads["receipts"]) == 12 and sum(r["o_current"] for r in reads["receipts"]) == 9
    figures = {name: tuple(reads[f"figures {name}"][0][k] for k in ("o_eligible_net", "o_held", "o_retained_platform"))
               for name in ("rupee", "usd", "usdapi", "usdlift")}
    # 20 donations of 100.00 at 11 %; the foreign ones, 8,907.40 each, wait for their final shares
    assert figures["rupee"] == (178000, 0, 22000)
    assert figures["usd"][:2] == figures["usdapi"][:2] == figures["usdlift"][:2] == (0, 792759)
    assert {s["o_metric"]: s["o_count"] for s in reads["status rupee"] if s["o_count"]} == {
        "exact": 11, "pending": 7, "unexplained": 1, "donations_without_settlement_line": 1}
    assert [(x["o_donation_id"], x["o_detail"]) for x in reads["holds usd"]] == [(h.usd, "settlement evidence withdrawn")]
    assert reads["holds rupee"] == reads["holds usdapi"] == reads["holds usdlift"] == []
    assert [(b["scope"], b["donation_id"], b["detail"]) for b in reads["blocks usd"] if b["reason"] == "fx_unreconciled"] == [
        ("creator", h.usd, "settlement evidence withdrawn")]
    assert _alerts(h.usd) == ["evidence_withdrawn"] and _alerts(h.usdapi) == _alerts(h.usdlift) == []
    with fixture_db() as conn:  # no function of 0122 to 0124 stores final shares: no receipt counts as verified yet
        assert conn.execute("SELECT public.ledger_fx_shares_settle(%s)", (h.usdlift,)).fetchone()[0] == "awaiting_evidence"
        assert conn.execute("SELECT count(*) FROM public.ledger_fx_share_settlements").fetchone()[0] == 0
    # the payout batch: 100.00 at 11 % each. What was left out is voided and stays owed
    assert _payout_lines(h.payout) == {h.paid: (8900, None, "4321"), h.unpaid: (8900, "account_missing", None)}
    assert (_voided(h.paid), _voided(h.unpaid)) == (0, 1)
    assert [tuple(reads[f"figures {name}"][0][k] for k in ("o_eligible_net", "o_held", "o_retained_platform",
                                                           "o_instructed_before", "o_balance"))
            for name in ("paid", "unpaid")] == [(8900, 0, 1100, 8900, 0), (8900, 0, 1100, 0, 8900)]
    assert h._payout_problem() == "balance_changed"  # since 0123: built before it, so its donations are not recorded


def _previewed(h: History, said) -> dict[str, str]:
    return {name: _class(h.clerk, said(row)) for name, row in h.rows.items()}


def _upgraded(migrate, h: History, rows: dict, reads: dict) -> float:
    """0124 adds its own empty tables and changes no stored row and no answer. The seconds it took."""
    seconds = migrate("0124")
    after = _rows()
    assert {t: after.pop(t) for t in NEW_TABLES} == dict.fromkeys(NEW_TABLES, [])
    assert after == rows and _reads(h) == reads
    _check_history(h)
    return seconds


def _checked() -> tuple[dict, dict]:
    """The reports of the accounting verifier and of the backup's protected-objects check on this database."""
    with db("hyperchat_readonly") as conn:
        report = verify.verify(conn, max_seconds=MAX_SECONDS)
    with fixture_db() as conn:
        version = conn.execute("SELECT version_num FROM public.alembic_version").fetchone()[0]
        backup = BackupSet(Path("/nonexistent"), "hc_backuptest_x_20260101T000000Z", {"alembic_version": version})
        return report, restore_check.invariants(conn, backup, version)


# ── the tests ───────────────────────────────────────────────────────────────────

def test_the_history_is_the_same_after_0124_and_only_the_owner_adds_to_it(old_db, record_property):
    h = History(old_db)
    _check_history(h)
    assert _previewed(h, _released) == {name: case[2] for name, case in CASES.items()}
    assert _previewed(h, _held) == {name: "unmatched" if name == "unmatched" else "pending" for name in CASES}
    rows, reads = _rows(), _reads(h)

    record_property("upgrade_seconds_small", round(_upgraded(old_db, h, rows, reads), 2))
    with fixture_db() as conn, conn.transaction(force_rollback=True):  # control: one changed hold is seen
        conn.execute("ALTER TABLE public.ledger_settlement_line_states DISABLE TRIGGER USER")
        assert conn.execute("UPDATE public.ledger_settlement_line_states SET on_hold = false WHERE line_id = (SELECT id FROM "
                            "public.ledger_settlement_lines WHERE line_ref = 'line_apiheld')").rowcount == 1
        changed = _rows_of(conn)
        assert [t for t in rows if changed[t] != rows[t]] == ["ledger_settlement_line_states"]

    undone = old_db("0123", down=True)  # nothing of the owner is stored yet
    assert undone.returncode == 0, undone.stderr[-1500:]
    assert _version() == "0123" and _rows() == rows and _reads(h) == reads
    # a passkey asked for at 0123, for a file of one new line; it lives two minutes
    uid, sid, auth = h.owner
    sha = secrets.token_hex(32)
    signed = {"provider": "razorpay", "rows": "1", "sha256": sha}
    asked = grant(make_verifier(), uid, sid, auth, {"action": "ledger.settlement.import", "target": f"settlement-file:{sha}",
                                                    "params": signed})
    waiting = _rows()
    assert [t for t in rows if waiting[t] != rows[t] and not t.startswith(("stepup_", "webauthn_"))] == []
    _upgraded(old_db, h, waiting, reads)

    # used after the upgrade: it does not name the unit of the amounts, so it is refused either way and nothing is stored
    def use(params_hash: str, consumed: str) -> dict:
        with db() as conn, conn.transaction():
            assert conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)", (
                asked["grant_id"], uid, sid, asked["action"], asked["target"], params_hash)).fetchone()[0] == consumed
            return conn.execute("SELECT public.ledger_settlement_import('razorpay', 'TEST-ONLY-history.csv', %s, 1000, "
                                "'razorpay-recon-1', 'minor', %s)", (sha, Jsonb([h.first]))).fetchone()[0]
    with fixture_db() as conn:
        today = conn.execute("SELECT public.stepup_params_hash(%s)", (Jsonb({**signed, "amount_unit": "minor"}),)).fetchone()[0]
    before = _rows()
    assert use(today, "mismatch") == {"result": "step_up_required"}  # as the API of 0124 asks
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="presented a step-up grant"):  # as the one of 0123 did
        use(asked["params_hash"], "ok")
    assert _rows() == before

    # the preview: what the API has read is classed as it is stored
    released = {name: case[3] for name, case in CASES.items()}
    assert _previewed(h, _released) == released
    assert _previewed(h, _held) == {name: case[4] for name, case in CASES.items()}
    with _asking_instead("false"):  # control: without the rule the file decides again, as at 0123
        assert _previewed(h, _released) == {name: case[2] for name, case in CASES.items()}
    assert {n for n, c in CASES.items() if c[2] != c[3]} == {"filethenapi", "apiheld", "heldbyfile", "splitB"}

    # the first import: the recorded owner's alone, and no stored line of a settlement the API has read changes
    file = [*(_released(row) for row in h.rows.values()), h.first]
    assert _import(h.clerk, file, unit_signed=True) == {"result": "not_owner"}  # the earlier recorded owner
    assert _import(h.owner, file, unit_signed=True, sha=h.sha) == {"result": "already_imported", "batch_id": h.batch}
    done = _import(h.owner, file, unit_signed=True)
    assert (done["result"], done["lines_new"], done["lines_existing"]) == ("imported", 1, 22), done
    assert done["classes"] == {"exact": 14, "pending": 5, "unexplained": 1, "unmatched": 1, "fx_difference": 2}
    assert Counter(done["classes"]) == Counter(released.values()) + Counter(exact=1)
    for name, case in CASES.items():
        assert (_state(f"line_{name}"), _matches(f"line_{name}")[-1][0]) == (case[5], case[3]), name
    assert _state("line_first") == RELEASED_FILE
    # the same for Stripe: the file's newer status is not stored
    assert _import(h.owner, [{**h.stripe, "provider_status": "available"}], provider="stripe", unit_signed=True)[
        "classes"] == {"unmatched": 1}
    assert _state("line_stripeapi") == (None, None, "stripe_api")
    later = _reads(h)
    assert [later[k] for k in later if k.startswith(("figures", "holds", "blocks"))] == [
        reads[k] for k in reads if k.startswith(("figures", "holds", "blocks"))]
    assert _alerts(h.usd) == ["evidence_withdrawn"]
    # the provider's next read changes a stored line as before
    assert _synced([_held(h.rows["lifted"])], receipt=False)["result"] == "applied"
    assert _state("line_lifted") == HELD_API and _matches("line_lifted")[-1][0] == "pending"

    # receipts: the old ones stay, count for the one-reference rule whatever their case, and are corrected by new ones
    old = _rows()["ledger_settlement_receipts"]
    for reference in ("UTRTWIN", "utrTwin", "utrplain", "statement1"):
        assert _receipt(None, None, reference, NET) == {"result": "duplicate_reference"}
    assert _receipt(None, "setl_HISTtwinB", "utrtwin", NET, supersedes=h.twins[1]) == {"result": "duplicate_reference"}
    assert _receipt(None, "setl_HISTfilethenapi", None, NET, supersedes=h.orphan) == {"result": "bad_request"}
    assert _receipt(h.clerk, "setl_HISTfirst", "UTRFIRST", NET) == {"result": "not_owner"}
    assert _receipt(None, "setl_HISTfirst", "UTRFIRST", NET) == {"result": "step_up_required"}
    # UTRFIRST is also on an old receipt of the Stripe partner: that bank has its own list
    for settlement, reference, amount, supersedes, expected in (
            ("setl_HISTtwinB", "UTRTWINB", NET, h.twins[1], ("matched", NET, NET, 0)),
            ("setl_HISTfilethenapi", "UTRORPHAN", NET, h.orphan, ("matched", NET, NET, 0)),
            ("setl_HISTliftfile", None, 0, h.statement, ("late", NET, None, None)),
            ("setl_HISTfirst", "UTRFIRST", NET, None, ("matched", NET, NET, 0))):
        assert _receipt(h.owner, settlement, reference, amount, supersedes=supersedes)["result"] == "recorded"
        assert _recon("razorpay", settlement) == [("bank_credit", *expected)]
    assert _recon("razorpay", "setl_HISTtwinA") == [("bank_credit", "matched", NET, NET, 0)]
    with fixture_db() as conn:
        assert conn.execute("SELECT r.source, r.actor_user_id::text, count(DISTINCT r.id), count(d.id) FROM "
                            "public.ledger_settlement_receipts r LEFT JOIN public.ledger_settlement_documents d "
                            "ON d.receipt_id = r.id WHERE r.actor_user_id IS NOT NULL GROUP BY 1, 2").fetchall() == [
            ("owner_passkey", h.owner[0], 4, 3)]
    stored = _rows()
    assert set(old) <= set(stored["ledger_settlement_receipts"]) and len(stored["ledger_settlement_receipts"]) == 16

    refused = old_db("0123", down=True)
    assert refused.returncode != 0 and "downgrade of 0124 refused" in refused.stderr
    assert _version() == "0124" and _rows() == stored


def test_the_verifier_and_the_backup_check_accept_the_history(old_db):
    """No false alarm on this history: before 0124, so that an alarm of the history itself is told apart, and after it."""
    History(old_db)
    checked = {"0123": _checked()}
    old_db("0124")
    checked["0124"] = _checked()
    # everything either of them reports, in one message. The verifier always names what it does not compare yet
    alarms = {version: ([f for f in report["findings"] if f["detail"].get("problem") != "baseline_unverified"],
                        {} if protected["ok"] is True else protected) for version, (report, protected) in checked.items()}
    assert alarms == {"0123": ([], {}), "0124": ([], {})}, json.dumps(alarms, default=str)
    for version, (report, _) in checked.items():
        assert report["status"] != "refused" and report["database"]["head"] == version, report
        assert pre_a5c(report)["findings"] == []  # that one entry, exactly as on an empty database


def test_without_a_recorded_owner_only_the_providers_api_adds_records(old_db):
    """0123 takes no new owner row while the payout safeguards are missing, and 0124 asks for that row."""
    who = _administrator("alone")
    _, pid = _inr_donation(_creator())
    row = _row("alone", pid)
    old_db("0123")
    assert _import(who, [row], unit_signed=False)["classes"] == {"exact": 1}
    old_db("0124")
    assert _import(who, [row], unit_signed=True) == {"result": "owner_unset"}
    assert _receipt(who, "setl_HISTalone", "UTRALONE", NET) == {"result": "owner_unset"}
    with pytest.raises(psycopg.Error) as closed:
        record_approver(who[0])
    assert closed.value.sqlstate == "HC123"
    assert _class(who, _held(row)) == "pending"  # reading needs no owner
    assert _synced([_held(row)], receipt=False)["result"] == "applied" and _state("line_alone") == HELD_API


# ── volume: how long the upgrade and one large import take ──────────────────────

LINES, RECEIPTS = 10_000, 20_000  # stored before the upgrade; 100 lines a settlement
KNOWN, NEW = 1_000, 2_000  # of the owner's file: lines the API has read, and new ones
BULK = f"""
    INSERT INTO public.ledger_settlement_batches (source, provider, label, sha256, size_bytes, format_version, amount_unit,
                                                  row_count, imported_by, grant_id)
        SELECT CASE WHEN q.api THEN 'razorpay_api' ELSE 'file' END, 'razorpay',
               CASE WHEN q.api THEN 'api:setl_VOL' || q.k ELSE 'TEST-ONLY-' || q.k || '.csv' END,
               encode(sha256(convert_to('volume' || q.k, 'UTF8')), 'hex'), 1000, 'razorpay-recon-1', 'minor', 100,
               CASE WHEN q.api THEN NULL ELSE gen_random_uuid() END, CASE WHEN q.api THEN NULL ELSE gen_random_uuid() END
        FROM (SELECT k, k <= {LINES // 200} AS api FROM generate_series(1, {LINES // 100}) k) q;
    INSERT INTO public.ledger_settlements (provider, provider_ref, first_batch_id)
        SELECT 'razorpay', 'setl_VOL' || k, b.id FROM generate_series(1, {LINES // 100}) k
        JOIN public.ledger_settlement_batches b ON b.sha256 = encode(sha256(convert_to('volume' || k, 'UTF8')), 'hex');
    INSERT INTO public.ledger_settlement_states (settlement_id, batch_id, status, utr)
        SELECT s.id, s.first_batch_id, 'processed', 'UTR' || s.provider_ref FROM public.ledger_settlements s;
    INSERT INTO public.ledger_settlement_lines (settlement_id, batch_id, line_ref, kind, provider_payment_id, currency,
                                                gross_minor, fee_minor, tax_minor, net_minor, occurred_at)
        SELECT s.id, s.first_batch_id, 'line_VOL' || n, 'payment', 'pay_VOL' || n, 'INR', 10000, 200, 36, 9764, '{WHEN}'
        FROM generate_series(1, {LINES}) n
        JOIN public.ledger_settlements s ON s.provider_ref = 'setl_VOL' || ((n - 1) / 100 + 1);
    INSERT INTO public.ledger_settlement_line_states (line_id, batch_id, settled, on_hold, settled_at)
        SELECT l.id, l.batch_id, true, right(l.line_ref, 1) = '0', '{WHEN}' FROM public.ledger_settlement_lines l;
    INSERT INTO public.ledger_settlement_matches (line_id, class, donation_id, ledger_entry_id, expected_inr_paise,
                                                  settled_inr_paise, diff_paise)
        SELECT l.id, CASE WHEN t.on_hold THEN 'pending' ELSE 'exact' END, g.donation_id, g.id, 10000,
               CASE WHEN NOT t.on_hold THEN 10000 END, CASE WHEN NOT t.on_hold THEN 0 END
        FROM public.ledger_settlement_lines l JOIN public.ledger_settlement_line_states t ON t.line_id = l.id
        JOIN public.ledger_entries g ON g.provider_payment_id = l.provider_payment_id AND g.entry_kind = 'gross_recognized';
    INSERT INTO public.ledger_settlement_receipts (provider, stage, settlement_ref, reference, currency, amount_minor,
                                                   received_on, source)
        SELECT 'razorpay', 'bank_credit', 'setl_OLD' || n, 'UTROLD' || n, 'INR', 9764, '2026-11-23', 'owner_entry'
        FROM generate_series(1, {RECEIPTS}) n
"""
COUNTED = ("ledger_entries", "ledger_settlement_batches", "ledger_settlements", "ledger_settlement_states",
           "ledger_settlement_lines", "ledger_settlement_line_states", "ledger_settlement_matches",
           "ledger_settlement_receipts", "ledger_settlement_reconciliations")


def _digests() -> dict[str, tuple]:
    """{table: (rows, a hash of all of them)}; a receipt without the two columns 0124 adds."""
    with fixture_db() as conn:
        return {t: conn.execute("SELECT count(*), md5(string_agg(md5((to_jsonb(t) - %s::text[])::text), '' ORDER BY t.id)) "
                                f"FROM public.{t} t", (["actor_user_id", "grant_id"] if t.endswith("_receipts") else [],)
                                ).fetchone() for t in COUNTED}


def test_the_upgrade_and_one_large_import_on_a_larger_history(old_db, record_property):
    """The seconds are in junit.xml. No limit is asserted but the suite's own: they depend on the machine. The import runs
    without a statement limit, so that the whole time is measured."""
    owner = _administrator("volume")
    record_approver(owner[0])
    did, _ = _inr_donation(_creator())
    old_db("0123")
    columns = ("entry_kind, component, currency, amount_minor, amount_inr_paise, provider, account, source_version, fee_bp, "
               "tds_bp, rate_id, rule_digest")
    with fixture_db() as conn:
        conn.execute(f"INSERT INTO public.ledger_entries (donation_id, streamer_id, provider_payment_id, {columns}) "
                     f"SELECT md5('volume' || n)::uuid, e.streamer_id, 'pay_VOL' || n, {columns} FROM public.ledger_entries e "
                     f"CROSS JOIN generate_series(1, {LINES + NEW}) n WHERE e.donation_id = %s", (did,))
        conn.execute(BULK)
        for table in COUNTED:
            conn.execute(f"ANALYZE public.{table}")
    before = _digests()
    assert before["ledger_settlement_matches"][0] == LINES and before["ledger_settlement_receipts"][0] == RECEIPTS
    record_property("upgrade_seconds_large", round(old_db("0124"), 2))
    assert _digests() == before

    numbers = [*range(1, KNOWN + 1), *range(LINES + 1, LINES + NEW + 1)]
    file = [_line(f"line_VOL{n}", f"pay_VOL{n}", 10000, settlement=f"setl_VOL{(n - 1) // 100 + 1}",
                  utr=f"UTRsetl_VOL{(n - 1) // 100 + 1}", fee=200, tax=36, when=WHEN) for n in numbers]
    started = time.monotonic()
    done = _import(owner, file, unit_signed=True, unlimited=True)
    record_property("import_seconds", round(time.monotonic() - started, 2))
    record_property("import_lines", len(file))
    record_property("ledger_rows", before["ledger_entries"][0])
    # every tenth stored line is held: the file calls it released and changes nothing
    assert (done["result"], done["lines_new"], done["lines_existing"], done["classes"]) == (
        "imported", NEW, KNOWN, {"exact": 2900, "pending": 100}), done
    after = _digests()
    assert after["ledger_settlement_line_states"][0] == LINES + NEW and after["ledger_settlement_matches"][0] == LINES + NEW
    assert after["ledger_settlement_receipts"] == before["ledger_settlement_receipts"]
    assert after["ledger_entries"] == before["ledger_entries"]
