"""Q-106 condition 3: every reader of the payment evidence is classified for the owner's record (0153, Q92-G5).

The owner's record is kept in its own append-only table, so each reader of the signed evidence says how it treats an
owner record:

  view  reads only payment_integrity_current; it sees an owner record once the view does (0153 changes the view).
  yes   reads payment_integrity_events itself and MUST also read the owner's records (0153 changes it, with a test).
  no    must NOT count an owner record, for the reason given.

The list is derived from the database catalog at head, never from a grep of the migrations: a function whose source
names the evidence, or a view whose definition does. A new reader, or one that no longer reads the evidence, fails
here until it is classified. The Python readers (SQL the application sends itself) are classified the same way.
"""

import re
from pathlib import Path

import pytest

from tests.integration import fixture_db, requires_db

EVIDENCE = re.compile(r"payment_integrity_(events|current)|payment_evidence_rows|payment_(provider|case)_current")

# Functions by name (all overloads), views by name: the 12 database readers at head (CI, 2026-12-19). Reasons in plain
# words; "yes" ones are changed by 0153. Readers reached only through these (the accounting, the 0085 missing-refund
# check, the payout_blocks view) need no entry of their own: they see what these see.
READERS = {
    # the current state itself
    "payment_evidence_rows": ("yes", "both sources and the one rule for which rows count (0157, design section 3)"),
    "payment_provider_current": ("yes", "the provider's own word per id, over the rows of payment_evidence_rows that count"),
    # 9159: two people say what a "closed" dispute meant. What decides about money reads payment_integrity_current
    "payment_case_current": ("yes", "the provider's word with what two people confirmed about it"),
    "payment_integrity_current": ("view", "the current state per id, with every confirmed outcome that counts"),
    "provider_case_fingerprint": ("yes", "the state both people saw; it changes with any event of the dispute"),
    "provider_case_report": ("view", "takes the case from payment_case_current"),
    "provider_case_answer": ("view", "takes the case from payment_case_current too"),
    "provider_case_read": ("view", "shows the case and its reports to an administrator"),
    "provider_cases_unread": ("view", "which waiting disputes the monitor reads by id"),
    # the signed path: writes or guards signed evidence only
    "razorpay_webhook_receive": ("no", "files signed evidence; a late event is stored and the view ranks it"),
    "stripe_webhook_receive": ("no", "files signed evidence; a late event is stored and the view ranks it"),
    # reached through the view only
    "donation_accounting_core": ("view", "the accounting reads the current state"),
    "payment_refund_queue": ("view", "the refund queue reads the current state"),
    "payment_accounting_resolve_both": ("view", "the H-BOTH release re-derives the reversal from the current state"),
    "ledger_fx_refund_settle": ("view", "0122: a refund's real cost; contradictory evidence records nothing"),
    "ledger_fx_shares_settle_pending": ("view", "0122: finds the refunds whose real cost is not recorded yet"),
    # direct readers that must count owner records
    "payment_evidence_fp": ("yes", "takes the references from the signed table and the owner's records (0157)"),
    "payment_owner_reversal_record": ("yes", "a finding ends only when the provider's word, this record included, matches"),
    "payment_payout_block_rows": ("yes", "evaluation_pending takes the newest evidence time from the signed table"),
    "payment_reversal_monitor": ("yes", "provider, withdrawn funds and refund-failed-after-processed are read from "
                                        "the signed table"),
    "payment_reconciler_record": ("yes", "a finding ends only when current evidence, owner records included, "
                                         "matches it"),
    "payment_razorpay_reconciler_record": ("yes", "the same for Razorpay (0157)"),
    # recovery of a lost PAYMENT (not a refund or dispute): any signed evidence at all refuses it
    "payment_recover_captured": ("no", "an owner record needs a completed payment, which recovery refuses first"),
    "payment_recover_captured_stripe": ("no", "an owner record needs a completed payment, which recovery refuses first"),
}

# SQL the application sends itself (path relative to backend/app). Files that only name the evidence in prose are "no".
PYTHON_READERS = {
    "payments/repository.py": ("view", "integrity views and the refund snapshot report; the snapshot query on the "
                                       "signed table is a report of signed snapshots only"),
    "payments/verify.py": ("yes", "the verifier replays the counting rule over both tables (WITH_OWNER, counted)"),
    "payments/lost_reversals.py": ("view", "the owner's review compares the provider with the current state"),
    "payments/accounting_ops.py": ("view", "the accounting plan reads the current state"),
    "payments/figures.py": ("view", "dispute_open reads the current state"),
    "ledger/check.py": ("view", "0122: names a processed refund whose real cost is not recorded"),
    "payments/accounting.py": ("no", "prose only"),
    "payments/integrity.py": ("no", "prose only"),
    "cli.py": ("no", "prose only (the report reads through repository.py)"),
}


def test_every_python_reader_of_the_evidence_is_classified():
    app = Path(__file__).resolve().parents[2] / "app"
    found = {p.relative_to(app).as_posix() for p in app.rglob("*.py") if EVIDENCE.search(p.read_text("utf-8"))}
    found.discard("backup/protected_objects.json")
    assert found == set(PYTHON_READERS), (sorted(found - set(PYTHON_READERS)), sorted(set(PYTHON_READERS) - found))


def test_every_classification_is_one_of_the_three():
    for name, (verdict, reason) in {**READERS, **PYTHON_READERS}.items():
        assert verdict in ("view", "yes", "no") and len(reason) >= 10, name


@requires_db
def test_every_database_reader_of_the_evidence_is_classified():
    with fixture_db() as conn:
        rows = conn.execute("""
            SELECT p.proname FROM pg_catalog.pg_proc p
            WHERE p.pronamespace = 'public'::regnamespace AND p.prosrc ~ %(any)s
            UNION
            SELECT c.relname FROM pg_catalog.pg_class c
            WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('v', 'm')
              AND pg_catalog.pg_get_viewdef(c.oid) ~ %(any)s""", {"any": EVIDENCE.pattern}).fetchall()
    found = {name for (name,) in rows} | {"payment_integrity_current"}  # the view itself reads the table
    missing, stale = sorted(found - set(READERS)), sorted(set(READERS) - found)
    assert not missing and not stale, f"unclassified readers {missing}; classified but not readers {stale}"
