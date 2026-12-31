"""The record of an international transfer (migration 0124, gate P-14) on PostgreSQL: CLOSED for every role, the recorded
owner with a passkey and the schema owner included. Behind the block every scenario without approved accounting rules is
refused with its own reason, both sums must add up, and nothing is ever filled in. What the tables and the record function
do once a later migration opens them is tested by dropping the CHECK in this disposable database only (`opened`); it is
always put back, and the last test reads its text.

Every payout, transfer and document here is a TEST-ONLY fixture, removed after each test."""

import secrets
import threading
import uuid
from datetime import date, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.routers.ledger_settlements import ReceiptDocument, transfer_step_up
from tests.integration import DOMAIN, acting_admin, db, fixture_db, make_user, requires_db
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import LEDGER, as_role
from tests.payments.test_ledger_payout_db import _build, _now, confirmed
from tests.payments.test_ledger_settlement_db import (  # noqa: F401 (_clean, importer: fixtures)
    REFUSED,
    TRANSFER_TABLES,
    _clean,
    _count,
    _document,
    _inr_donation,
    _line,
    _pay_id,
    _ref,
    importer,
)
from tests.payments.test_ledger_stripe_db import _rate, _spost, _stripe_paid
from tests.payments.test_payout_batches_db import forget_approvers
from tests.stepup import session_read_check
from tests.stepup.test_stepup_db import enrolled, verifier  # noqa: F401 (verifier: importer's fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
BLOCK = "ledger_settlement_transfers_arrangement_check"
TRANSFERS = "public.ledger_settlement_transfers"
PREVIEW = "SELECT public.ledger_settlement_transfer_preview(%s, %s)"
RECORD = "SELECT public.ledger_settlement_transfer_record(%s)"
CHILDREN_FIRST = ("ledger_settlement_transfer_deductions", "ledger_settlement_transfer_payouts",
                  "ledger_settlement_documents", "ledger_settlement_retention_classes",
                  "ledger_settlement_transfer_retentions", "ledger_settlement_transfers")


def _block() -> tuple | None:
    with fixture_db() as conn:
        return conn.execute("SELECT pg_get_constraintdef(oid), convalidated, contype::text FROM pg_constraint "
                            "WHERE conrelid = %s::regclass AND conname = %s", (TRANSFERS, BLOCK)).fetchone()


@pytest.fixture(autouse=True)
def _clean_transfers(_clean):  # noqa: F811 (set up after the settlement cleanup, so torn down before it)
    yield
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_fx_settlements DISABLE TRIGGER ledger_fx_settlements_append_only")
        conn.execute("DELETE FROM public.ledger_fx_settlements WHERE evidence_ref = 'TESTtransfer'")
        conn.execute("ALTER TABLE public.ledger_fx_settlements ENABLE TRIGGER ledger_fx_settlements_append_only")
        for t in CHILDREN_FIRST:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")


@pytest.fixture
def opened(_clean):  # noqa: F811
    """TEST-ONLY: what a later migration would do. Put back whether the test passes or fails."""
    try:
        with fixture_db() as conn:
            conn.execute(f"ALTER TABLE {TRANSFERS} DROP CONSTRAINT {BLOCK}")
        yield
    finally:
        with fixture_db() as conn, conn.transaction():
            for t in CHILDREN_FIRST:
                conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
                conn.execute(f"DELETE FROM public.{t}")
                conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")
            if conn.execute("SELECT NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = %s::regclass AND "
                            "conname = %s)", (TRANSFERS, BLOCK)).fetchone()[0]:
                conn.execute(f"ALTER TABLE {TRANSFERS} ADD CONSTRAINT {BLOCK} CHECK (false)")
        assert _block() == ("CHECK (false)", True, "c")


def _status(ref: str, status: str) -> None:
    """The provider's payout status, which only the API sync stores."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.ledger_settlement_states (settlement_id, batch_id, status) SELECT s.id, "
                     "l.batch_id, %s FROM public.ledger_settlements s JOIN public.ledger_settlement_lines l "
                     "ON l.settlement_id = s.id WHERE s.provider_ref = %s LIMIT 1", (status, ref))


def _payout(importer, net: int = 1_000_000, *, currency: str = "USD", status: str | None = "paid",  # noqa: F811
            line_status: str = "available", pid: str | None = None) -> str:
    ref = _ref("po_TEST")
    result, _ = importer([_line(_ref("txn_"), pid or "pi_TEST" + secrets.token_hex(6), net, currency=currency,
                                settlement=ref, utr=None, settled=None, status=line_status)],
                         provider="stripe", fmt="stripe-itemised-1")
    assert result["result"] == "imported", result
    if status is not None:
        _status(ref, status)
    return ref


def _transfer(*payouts: tuple[str, int], **kw) -> dict:
    """The simplest transfer: every payout whole, nothing deducted or kept. Unknown values stay None."""
    return {"source_currency": "USD", "sent_minor": sum(c for _, c in payouts), "received_inr_paise": None, "rate": None,
            "reference": None, "sent_on": None, "received_on": None, "note": None, "supersedes": None,
            "payouts": [{"payout_ref": r, "covered_minor": c} for r, c in payouts], "deductions": [], "retentions": [],
            "documents": [_document()], **kw}


def _deduction(record: dict, currency: str, amount: int, **kw) -> dict:
    return {"reason": "partner fee, as its statement says", "currency": currency, "amount_minor": amount,
            "document_sha256": record["documents"][0]["sha256"], **kw}


def _preview(uid: str, record) -> str:
    with db() as conn:
        return conn.execute(PREVIEW, (uid, Jsonb(record))).fetchone()[0]["result"]


def _bare(record) -> str:
    """The record function with no passkey at all."""
    with db() as conn, conn.transaction():
        return conn.execute(RECORD, (Jsonb(record),)).fetchone()[0]["result"]


def _record(importer, record: dict, *, who=None, signed: dict | None = None) -> dict:  # noqa: F811
    target, params = transfer_step_up({**record, **(signed or {})}, [ReceiptDocument(**d) for d in record["documents"]])
    return importer.present("ledger.settlement.transfer", target, params,
                            lambda conn: conn.execute(RECORD, (Jsonb(record),)).fetchone()[0], who=who)


def _nothing_stored() -> bool:
    return all(_count(t) == 0 for t in TRANSFER_TABLES)


# ── closed for everyone ─────────────────────────────────────────────────────────────────────────────────────────────

def test_the_simplest_whole_transfer_is_refused_even_for_the_recorded_owner_with_a_passkey(importer):  # noqa: F811
    record = _transfer((_payout(importer), 1_000_000), received_inr_paise=83_120_000, rate="83.12", reference="UTRTRF1",
                       sent_on=date.today().isoformat())
    assert _preview(importer.uid, record) == "arrangement_not_approved"
    assert _bare(record) == "arrangement_not_approved"
    assert _record(importer, record) == {"result": "arrangement_not_approved"} and _nothing_stored()


def _raw(conn, **kw) -> int:
    row = {"source_currency": "USD", "sent_minor": 100, "actor_user_id": "0" * 8 + "-0000-4000-8000-" + "0" * 12,
           "grant_id": None, **kw}
    row["grant_id"] = row["grant_id"] or conn.execute("SELECT gen_random_uuid()").fetchone()[0]
    return conn.execute(f"INSERT INTO {TRANSFERS} ({', '.join(row)}) VALUES ({', '.join(['%s'] * len(row))}) "
                        "RETURNING id", tuple(row.values())).fetchone()[0]


def test_the_table_refuses_every_row_with_the_owner_guard_off_too_and_no_part_exists_without_a_transfer():
    with fixture_db() as conn, pytest.raises(REFUSED, match="passkey of the recorded owner"), conn.transaction():
        _raw(conn)
    with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation, match=BLOCK), conn.transaction():
        conn.execute(f"ALTER TABLE {TRANSFERS} DISABLE TRIGGER ledger_settlement_transfers_owner_guard")
        _raw(conn)
    parts = {
        "ledger_settlement_transfer_payouts": "(transfer_id, settlement_id, covered_minor) VALUES (1, 1, 1)",
        "ledger_settlement_transfer_retentions": "(transfer_id, currency, amount_minor) VALUES (1, 'USD', 1)",
        "ledger_settlement_transfer_deductions": "(transfer_id, document_id, reason, currency, amount_minor) "
                                                 "VALUES (1, 1, 'x', 'USD', 1)",
        "ledger_settlement_documents": "(transfer_id, kind, sha256, name) VALUES (1, 'fira', repeat('a', 64), 'x.pdf')",
        "ledger_settlement_retention_classes": "(retention_id, classification, actor_user_id, grant_id) VALUES "
                                               "(1, 'x', gen_random_uuid(), gen_random_uuid())"}
    assert {*parts, "ledger_settlement_transfers"} == set(TRANSFER_TABLES) == set(CHILDREN_FIRST)
    for table, values in parts.items():
        with fixture_db() as conn, pytest.raises(REFUSED, match="passkey of the recorded owner"), conn.transaction():
            conn.execute(f"INSERT INTO public.{table} {values}")
        with fixture_db() as conn, pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(f"ALTER TABLE public.{table} DISABLE TRIGGER {table}_owner_guard")
            conn.execute(f"INSERT INTO public.{table} {values}")
    assert _nothing_stored()


@pytest.mark.parametrize("role", ["hyperchat_worker", "hyperchat_auth", "hyperchat_readonly", LEDGER])
def test_no_other_role_may_call_the_transfer_functions_and_the_app_cannot_open_the_block(role):
    for sql in (RECORD % "'{}'", "SELECT public.ledger_settlement_transfer_preview(gen_random_uuid(), '{}')",
                "SELECT * FROM public.ledger_settlement_transfers_list()"):
        with as_role(role) as conn, pytest.raises(REFUSED):
            conn.execute(sql)
    with db() as conn, pytest.raises(REFUSED):
        conn.execute(f"ALTER TABLE {TRANSFERS} DROP CONSTRAINT {BLOCK}")
    with db() as conn, pytest.raises(REFUSED):
        conn.execute("SELECT public.ledger_settlement_transfer_check('{}')")


# ── each scenario without approved rules has its own refusal; a gap is never explained away ─────────────────────────

def test_partial_combined_deducted_and_kept_amounts_are_each_refused_with_their_own_reason(importer):  # noqa: F811
    a, b = _payout(importer), _payout(importer, 500_000)
    assert _preview(importer.uid, _transfer((a, 400_000))) == "partial_transfer_rules_not_approved"
    assert _preview(importer.uid, _transfer((a, 1_000_000), (b, 500_000))) == "combined_transfer_rules_not_approved"
    fee = _transfer((a, 1_000_000), sent_minor=990_000)
    fee["deductions"] = [_deduction(fee, "USD", 10_000)]
    assert _preview(importer.uid, fee) == "deduction_rules_not_approved"
    kept = _transfer((a, 1_000_000), sent_minor=990_000, retentions=[{"currency": "USD", "amount_minor": 10_000}])
    assert _preview(importer.uid, kept) == "retention_rules_not_approved"
    for record in (fee, kept):  # the same transfer without saying where the money went
        assert _preview(importer.uid, {**record, "deductions": [], "retentions": []}) == "unexplained_difference"
    for record in (fee, kept):
        assert _record(importer, record)["result"].endswith("_rules_not_approved")
    assert _nothing_stored()


@pytest.mark.parametrize("rate, received, want", [
    ("83.12", 83_120_000, "arrangement_not_approved"),
    ("83.12", 83_125_000, "arrangement_not_approved"),  # allowed: 0.005 x 1,000,000 cents + 0.5 = 5,000.5 paise
    ("83.12", 83_125_001, "unexplained_difference"),
    ("83.12", 83_115_000, "arrangement_not_approved"),
    ("83.12", 83_114_999, "unexplained_difference"),
    ("83.1234", 83_123_450, "arrangement_not_approved"),  # allowed: 50.5 paise
    ("83.1234", 83_123_451, "unexplained_difference"),
    ("83", 83_500_000, "arrangement_not_approved"),  # allowed: 500,000.5 paise: the precision that was typed
    ("83", 83_500_001, "unexplained_difference"),
    (None, 1, "arrangement_not_approved"),  # one of the two is unknown: nothing to compare, nothing calculated
    ("83.12", None, "arrangement_not_approved"),
])
def test_the_inr_side_allows_only_the_rounding_of_the_typed_rate(importer, rate, received, want):  # noqa: F811
    record = _transfer((_payout(importer), 1_000_000), rate=rate, received_inr_paise=received)
    assert _preview(importer.uid, record) == want


def test_an_inr_deduction_counts_on_the_inr_side_only_and_is_never_converted(importer):  # noqa: F811
    record = _transfer((_payout(importer), 1_000_000), rate="83.1234", received_inr_paise=83_123_400 - 59_000)
    assert _preview(importer.uid, record) == "unexplained_difference"
    record["deductions"] = [_deduction(record, "INR", 59_000)]
    assert _preview(importer.uid, record) == "deduction_rules_not_approved"
    record["deductions"] = [_deduction(record, "INR", 59_000 + 51)]
    assert _preview(importer.uid, record) == "unexplained_difference"
    record["deductions"] = [_deduction(record, "INR", 59_000)]
    record["sent_minor"] -= 700  # the USD side is checked on its own: an INR deduction does not explain it
    assert _preview(importer.uid, record) == "unexplained_difference"


def test_a_payout_must_be_final_in_the_transfers_currency_and_not_covered_twice(importer):  # noqa: F811
    uid = importer.uid
    assert _preview(uid, _transfer(("po_TESTunknown", 5))) == "payout_not_final"
    for state in ({"status": None}, {"status": "in_transit"}, {"line_status": "pending"}):
        assert _preview(uid, _transfer((_payout(importer, **state), 1_000_000))) == "payout_not_final", state
    late = _payout(importer)
    _status(late, "failed")  # the newest status governs
    assert _preview(uid, _transfer((late, 1_000_000))) == "payout_not_final"
    good = _payout(importer)
    assert _preview(uid, _transfer((good, 1_000_001))) == "over_allocated"
    assert _preview(uid, _transfer((_payout(importer, currency="EUR"), 1_000_000))) == "bad_currency"
    assert _preview(uid, _transfer((good, 1_000_000), source_currency="JPY")) == "bad_currency"  # no known minor unit
    assert _preview(uid, _transfer((good, 1_000_000), source_currency="INR")) == "bad_currency"
    kept = _transfer((good, 1_000_000), retentions=[{"currency": "INR", "amount_minor": 5}])
    assert _preview(uid, kept) == "bad_currency"
    fee = _transfer((good, 1_000_000))
    assert _preview(uid, {**fee, "deductions": [_deduction(fee, "EUR", 5)]}) == "bad_currency"
    assert _preview(uid, _transfer((good, 1_000_000), supersedes=99_999_999)) == "not_found"


def test_a_malformed_or_incomplete_record_is_refused_never_completed(importer):  # noqa: F811
    good = _transfer((_payout(importer), 1_000_000))
    assert _preview(importer.uid, good) == "arrangement_not_approved"
    line = good["payouts"][0]
    for key in good:
        assert _preview(importer.uid, {k: v for k, v in good.items() if k != key}) == "bad_request", key
    for bad in ({"extra": 1}, {"source_currency": None}, {"source_currency": "usd"}, {"sent_minor": 0}, {"sent_minor": -1},
                {"sent_minor": 1.5}, {"sent_minor": "100"}, {"sent_minor": None}, {"sent_minor": 10**13},
                {"received_inr_paise": 0}, {"received_inr_paise": "5"}, {"rate": 83.12}, {"rate": "0"}, {"rate": "0.00"},
                {"rate": "83,12"}, {"rate": "083.12"}, {"rate": "83."}, {"rate": "-1"}, {"reference": "a b"},
                {"reference": ""}, {"sent_on": "2026-02-30"}, {"sent_on": "2019-12-31"}, {"sent_on": 20260101},
                {"received_on": (date.today() + timedelta(days=5)).isoformat()}, {"note": ""}, {"note": " x"},
                {"note": "two\nlines"}, {"note": "x" * 501}, {"supersedes": 0}, {"supersedes": "1"}, {"payouts": []},
                {"payouts": {}}, {"payouts": ["x"]}, {"payouts": [line, line]}, {"payouts": [{**line, "x": 1}]},
                {"payouts": [{**line, "covered_minor": 0}]}, {"payouts": [{**line, "payout_ref": None}]},
                {"payouts": [{**line, "payout_ref": f"po_{n}"} for n in range(11)]}, {"documents": []},
                {"documents": [{**good["documents"][0], "kind": "invoice"}]}, {"documents": good["documents"] * 2},
                {"documents": [_document() for _ in range(21)]}, {"retentions": [{"currency": "USD"}]},
                {"retentions": [{"currency": "USD", "amount_minor": 1}] * 11},
                {"retentions": [{"currency": "USD", "amount_minor": 1, "classification": "fee"}]},
                {"deductions": [_deduction(good, "USD", 5, document_sha256="a" * 64)]},  # no document of its own
                {"deductions": [_deduction(good, "USD", 5, document_sha256=None)]},
                {"deductions": [_deduction(good, "USD", 5, reason="")]}, {"deductions": [_deduction(good, "usd", 5)]},
                {"deductions": [_deduction(good, "USD", 5)] * 11}):
        assert _preview(importer.uid, {**good, **bad}) == "bad_request", bad
    for bad in ([], None, "x", 5):
        assert _preview(importer.uid, bad) == "bad_request" and _bare(bad) == "bad_request", bad
    assert _nothing_stored()


def test_only_a_signed_in_administrator_previews_and_without_a_recorded_owner_nothing_goes_further(importer):  # noqa: F811
    """Called directly as hyperchat_app, while the recorded owner is signed in throughout."""
    record = _transfer((_payout(importer), 1_000_000))
    absent = {"unknown": str(uuid.uuid4()), "nobody": None,
              "never": make_user(f"trf-never-{secrets.token_hex(4)}{DOMAIN}", role="admin")}
    changes = {"revoked": "UPDATE public.sessions SET revoked_at = now() WHERE user_id = %s",
               "idle": "UPDATE public.sessions SET idle_expires_at = now() WHERE user_id = %s",
               "over": "UPDATE public.sessions SET absolute_expires_at = now() WHERE user_id = %s",
               "off": "UPDATE public.users SET is_active = false WHERE id = %s",
               "demoted": "UPDATE public.users SET role = 'user' WHERE id = %s"}
    for name, change in changes.items():
        absent[name] = acting_admin().user.id
        assert _preview(absent[name], record) == "arrangement_not_approved", name  # signed in: past the check
        with fixture_db() as conn:
            conn.execute(change, (absent[name],))
    for name, who in absent.items():
        assert _preview(who, record) == "not_authorized", name
    forget_approvers()
    assert _preview(importer.uid, record) == "owner_unset" and _bare(record) == "owner_unset"


@pytest.mark.parametrize("case", session_read_check.CASES)
def test_the_transfer_preview_follows_the_common_first_check(importer, case):  # noqa: F811
    record = Jsonb(_transfer((_payout(importer), 1_000_000)))

    def read(conn, who):
        result = conn.execute(PREVIEW, (who, record)).fetchone()[0]["result"]
        return "ok" if result == "arrangement_not_approved" else result  # past the check, then closed (gate P-14)
    session_read_check.CASES[case](read)


# ── what a later migration opens (the CHECK dropped here only) ──────────────────────────────────────────────────────

def _list() -> list[dict]:
    with db() as conn:
        cur = conn.execute("SELECT * FROM public.ledger_settlement_transfers_list()")
        return [dict(zip([c.name for c in cur.description], r)) for r in cur.fetchall()]


def test_an_opened_record_needs_the_owners_passkey_for_exactly_its_values_and_keeps_unknown_values_empty(
        importer, verifier, opened):  # noqa: F811
    record = _transfer((_payout(importer), 1_000_000), note="unknown until the bank's advice")
    assert _bare(record) == "step_up_required"
    with pytest.raises(REFUSED):
        _record(importer, record, signed={"sent_minor": 999_999})
    with pytest.raises(REFUSED):
        _record(importer, record, signed={"rate": "83.12"})
    assert _record(importer, record, who=enrolled(verifier, "trf-other-" + secrets.token_hex(4))) == {"result": "not_owner"}
    assert _nothing_stored()
    got = _record(importer, record)
    assert got["result"] == "recorded"
    row, = _list()
    assert (row["o_id"], row["o_source_currency"], row["o_sent_minor"], row["o_current"]) == (
        got["transfer_id"], "USD", 1_000_000, True)
    assert all(row[k] is None for k in ("o_received_inr_paise", "o_rate", "o_reference", "o_sent_on", "o_received_on",
                                        "o_supersedes_id"))
    assert (row["o_payouts"], row["o_documents"], row["o_deductions"], row["o_retentions"]) == (
        record["payouts"], record["documents"], [], [])
    with fixture_db() as conn:
        assert conn.execute(f"SELECT t.actor_user_id::text, g.claimed_at IS NOT NULL FROM {TRANSFERS} t JOIN "
                            "public.stepup_grants g ON g.id = t.grant_id").fetchall() == [(importer.uid, True)]
        for table in ("ledger_settlement_transfers", "ledger_settlement_transfer_payouts", "ledger_settlement_documents"):
            for sql in (f"DELETE FROM public.{table}", f"TRUNCATE public.{table} CASCADE"):
                with pytest.raises(psycopg.Error, match="append-only"):
                    conn.execute(sql)
        with pytest.raises(REFUSED, match="passkey of the recorded owner"):  # a grant of an earlier change
            conn.execute("INSERT INTO public.ledger_settlement_documents (transfer_id, kind, sha256, name) "
                         "VALUES (%s, 'fira', repeat('c', 64), 'late.pdf')", (got["transfer_id"],))


def test_opened_a_payout_is_covered_once_and_a_correction_replaces_its_own_share(importer, opened):  # noqa: F811
    payout, other = _payout(importer), _payout(importer)
    first = _record(importer, _transfer((payout, 1_000_000), reference="UtrTrf1"))["transfer_id"]
    assert _preview(importer.uid, _transfer((payout, 1))) == "over_allocated"
    assert _preview(importer.uid, _transfer((other, 1_000_000), reference="UTRTRF1")) == "duplicate_reference"
    assert importer.receipt(reference="utrtrf1", amount=5) == {"result": "duplicate_reference"}
    fixed = _record(importer, _transfer((payout, 1_000_000), reference="UTRTRF1", supersedes=first))
    assert fixed["result"] == "recorded"
    assert _preview(importer.uid, _transfer((payout, 1_000_000), supersedes=first)) == "already_superseded"
    assert [(r["o_id"], r["o_supersedes_id"], r["o_current"]) for r in _list()] == [
        (fixed["transfer_id"], first, True), (first, None, False)]
    assert importer.receipt(reference="UTRBANK9", amount=5)["result"] == "recorded"
    assert _preview(importer.uid, _transfer((other, 1_000_000), reference="utrbank9")) == "duplicate_reference"
    for left in ({"deductions": True}, {"retentions": True}):  # opening the block approves no accounting rule
        record = _transfer((other, 1_000_000), sent_minor=999_000)
        record |= ({"deductions": [_deduction(record, "USD", 1_000)]} if "deductions" in left else
                   {"retentions": [{"currency": "USD", "amount_minor": 1_000}]})
        assert _record(importer, record)["result"].endswith("_rules_not_approved")


def test_a_correction_of_a_transfer_already_used_for_settlement_is_refused(importer, opened):  # noqa: F811
    sid = _creator()
    did = _stripe_paid(sid, "100", "USD", rate_id=_rate("89.074"), rate="89.074")
    assert _spost(did) == "recognized"
    payout = _payout(importer, 10_000, pid=_pay_id(did))
    first = _record(importer, _transfer((payout, 10_000)))["transfer_id"]
    fix = _transfer((payout, 10_000), supersedes=first)
    assert _preview(importer.uid, fix) == "preview"
    with fixture_db() as conn:  # TEST-ONLY: the donation's final settlement record (no function writes one for Stripe yet)
        conn.execute("INSERT INTO public.ledger_fx_settlements (donation_id, streamer_id, provider, currency, amount_minor, "
                     "provisional_inr_paise, provisional_rate, settled_inr_paise, actual_rate, difference_paise, "
                     "gross_entry_id, evidence_kind, evidence_line_id, evidence_match_id, evidence_ref) "
                     "SELECT m.donation_id, %s, 'razorpay', 'USD', 10000, 890740, 89.074, 890740, 89.074, 0, "
                     "m.ledger_entry_id, 'razorpay_settlement_line', l.id, m.id, 'TESTtransfer' "
                     "FROM public.ledger_settlement_lines l JOIN public.ledger_settlement_matches m ON m.line_id = l.id "
                     "WHERE l.provider_payment_id = %s", (sid, _pay_id(did)))
    assert _preview(importer.uid, fix) == "already_used_for_settlement"
    assert _record(importer, fix) == {"result": "already_used_for_settlement"}
    assert _count("ledger_settlement_transfers") == 1


DEDUCT = ("INSERT INTO public.ledger_settlement_transfer_deductions (transfer_id, document_id, reason, currency, "
          "amount_minor) VALUES (%s, %s, 'wire fee', %s, 5)")


def _raw_shapes(conn, a: str, b: str) -> tuple[int, int, int]:
    """Raw rows: payout a partly in both transfers, b combined with it, deductions in both currencies and kept money."""
    guarded = [t for t in TRANSFER_TABLES if t != "ledger_settlement_retention_classes"]
    for t in guarded:
        conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_owner_guard")
    ids = [conn.execute("SELECT id FROM public.ledger_settlements WHERE provider_ref = %s", (r,)).fetchone()[0]
           for r in (a, b)]
    one, two = _raw(conn), _raw(conn)
    for transfer, settlement, covered in ((one, ids[0], 4_000), (two, ids[0], 6_000), (two, ids[1], 10_000)):
        conn.execute("INSERT INTO public.ledger_settlement_transfer_payouts VALUES (%s, %s, %s)",
                     (transfer, settlement, covered))
    doc = conn.execute("INSERT INTO public.ledger_settlement_documents (transfer_id, kind, sha256, name) VALUES "
                       "(%s, 'partner_statement', repeat('d', 64), 'x.pdf') RETURNING id", (one,)).fetchone()[0]
    for currency in ("USD", "INR"):
        conn.execute(DEDUCT, (one, doc, currency))
    conn.execute("INSERT INTO public.ledger_settlement_transfer_retentions (transfer_id, currency, amount_minor) "
                 "VALUES (%s, 'USD', 7)", (one,))
    for t in guarded:
        conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_owner_guard")
    return one, two, doc


def test_the_tables_hold_partial_combined_deducted_and_kept_amounts_for_the_rules_to_come(importer, opened):  # noqa: F811
    """Q-114: the shape is not 'one whole payout per transfer'."""
    refs = _payout(importer), _payout(importer)
    with fixture_db() as conn, conn.transaction(force_rollback=True):
        one, two, doc = _raw_shapes(conn, *refs)
        for t in ("ledger_settlement_documents", "ledger_settlement_transfer_deductions"):
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_owner_guard")
        kept = conn.execute("SELECT o_retentions FROM public.ledger_settlement_transfers_list() WHERE o_id = %s",
                            (one,)).fetchone()[0]
        assert kept == [{"currency": "USD", "amount_minor": 7, "classification": None}]  # never a cost by default
        with pytest.raises(psycopg.errors.ForeignKeyViolation), conn.transaction():
            conn.execute(DEDUCT, (two, doc, "USD"))  # another transfer's document proves nothing
        with pytest.raises(psycopg.errors.CheckViolation), conn.transaction():  # a document belongs to one record
            conn.execute("INSERT INTO public.ledger_settlement_documents (kind, sha256, name) VALUES "
                         "('fira', repeat('e', 64), 'x.pdf')")


def test_even_an_opened_record_never_makes_earnings_payable_or_builds_a_payout(importer, opened):  # noqa: F811
    sid = _creator()
    did = _stripe_paid(sid, "100", "USD", rate_id=_rate("89.074"), rate="89.074")
    assert _spost(did) == "recognized"
    payout, second = _payout(importer, 10_000, pid=_pay_id(did)), _payout(importer, 10_000)
    domestic = _creator()
    _inr_donation(domestic)
    as_of = _now()
    # every evaluation keeps one row and needs a later moment than the one before; only one that is not nothing_payable counts
    watched = ("ledger_entries", "ledger_fx_settlements",
               "ledger_payout_instructions WHERE outcome <> 'nothing_payable'", "ledger_payout_batches",
               "ledger_adjustments", "ledger_settlement_reconciliations", "ledger_settlement_matches", "system_alerts")

    def state():
        with fixture_db() as conn:
            return [conn.execute(f"SELECT count(*) FROM public.{t}").fetchone()[0] for t in watched] + [
                conn.execute("SELECT * FROM public.ledger_payout_figures(%s, %s)", (s, as_of)).fetchall()
                for s in (sid, domestic)] + [
                conn.execute("SELECT o_donation_id FROM public.ledger_fx_unsettled(%s, %s)", (sid, as_of)).fetchall()]
    before = state()
    assert before[-1] and _build(sid)[0] == "nothing_payable" and state() == before
    got = _record(importer, _transfer((payout, 10_000), received_inr_paise=890_740, rate="89.074"))
    assert got["result"] == "recorded" and state() == before
    assert _build(sid)[0] == "nothing_payable" and state() == before
    with fixture_db() as conn, conn.transaction():  # the shapes no rule is approved for, around their refusals
        _raw_shapes(conn, payout, second)
    assert state() == before and _build(sid)[0] == "nothing_payable" and state() == before


@pytest.mark.parametrize("correction, want", [(False, "over_allocated"), (True, "already_superseded")])
def test_two_writers_at_the_same_moment_wait_for_each_other(importer, opened, correction, want):  # noqa: F811
    record = _transfer((_payout(importer), 1_000_000))
    if correction:
        record["supersedes"] = _record(importer, record)["transfer_id"]
    second: list[str] = []
    other = threading.Thread(target=lambda: second.append(_bare(record)))

    def first(conn):
        result = conn.execute(RECORD, (Jsonb(record),)).fetchone()[0]["result"]
        other.start()
        other.join(1)
        assert other.is_alive()  # it waits for this transaction; without the lock it would ask for a passkey
        return result
    target, params = transfer_step_up(record, [ReceiptDocument(**d) for d in record["documents"]])
    assert importer.present("ledger.settlement.transfer", target, params, first) == "recorded"
    other.join(30)
    assert second == [want]


def test_only_the_transfers_own_functions_name_its_tables():
    """No payout, FX, commission or reconciliation function reads a transfer; the receipt only refuses its reference."""
    with fixture_db() as conn:
        users = {r[0] for r in conn.execute(
            "SELECT proname::text FROM pg_proc WHERE pronamespace = 'public'::regnamespace AND prosrc ~* "
            "'ledger_settlement_(transfers|transfer_payouts|transfer_deductions|transfer_retentions|retention_classes)\\M'")}
    assert users == {"ledger_settlement_transfer_check", "ledger_settlement_transfer_record", "ledger_settlement_transfers_list",
                     "ledger_settlement_receipt_record", "ledger_settlement_owner_guard"}


def test_the_block_is_in_place_after_every_test_above():
    assert _block() == ("CHECK (false)", True, "c") and _nothing_stored()
