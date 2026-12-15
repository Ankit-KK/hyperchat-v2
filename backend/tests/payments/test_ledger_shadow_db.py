"""The shadow comparison (app.ledger.shadow) against PostgreSQL: a paid donation the ledger lacks is never a zero balance,
every V2 creator is reported, all reads share one snapshot, and a run reads only. Synthetic data only."""

import json

import psycopg
import pytest
from psycopg import sql

from app.ledger import shadow
from tests.integration import db, fixture_db, make_streamer, requires_db
from tests.payments.test_accounting_db import _apply, _creator, _evidence, _paid, _ref, _settle
from tests.payments.test_ledger_db import _post
from tests.payments.test_ledger_shadow_units import OWNER, _write
from tests.payments.test_ledger_stripe_db import _rate, _spost, _stripe_paid
from tests.payments.test_stripe_db import stripe  # noqa: F401 (the fixture sapp needs)
from tests.payments.test_stripe_reversals_db import paid, ref, refund, sapp, send  # noqa: F401 (fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
CLEAN_SLUG = "authtest-shadow-clean"


def _slug(sid: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT streamer_slug FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]


def _v1(creators: dict[str, list[str]]) -> dict:
    """A V1 export: {slug: payment ids}, each an unpaid INR 100 donation at 11 %."""
    ids = {slug: f"c{i}" for i, slug in enumerate(creators)}
    return {"creators": [{"id": c, "slug": s, "platform_fee": "11", "status": "active"} for s, c in ids.items()],
            "transactions": [{"id": f"t-{p}", "creator_id": ids[s], "razorpay_payment_id": p, "razorpay_account": "A",
                              "currency": "INR", "amount": "100.00", "net_amount": "89.00", "amount_inr": "100.00",
                              "net_amount_inr": "89.00", "platform_fee": "11", "status": "pending",
                              "refunded_amount": "0.00"} for s, payments in creators.items() for p in payments],
            "payouts": [], "payout_payments": [], "payout_deductions": [], "currency_rates": []}


@pytest.fixture
def clean():
    """(slug, payment) of a creator both systems agree on, so a run with nothing else wrong is ok."""
    sid = make_streamer(CLEAN_SLUG)
    did, pid = _paid(sid)
    assert _post(did) == "recognized"
    return CLEAN_SLUG, pid


def _run(v1: dict, conn=None) -> dict:
    inputs = shadow.parse_owner_inputs(OWNER)
    if conn is not None:
        return shadow.run(conn, v1, inputs)
    with db("hyperchat_readonly") as conn:
        return shadow.run(conn, v1, inputs)


def _row(report: dict, slug: str) -> dict:
    (row,) = [c for c in report["creators"] if c["creator"] == slug]
    return row


def _states(report: dict, slug: str) -> dict:
    return {p["state"]: (p["complete"], p["donations"]) for p in report["v2_ledger"]["postings"]
            if p["creator"] == slug}


# ── a paid donation the ledger lacks ────────────────────────────────────────

@pytest.mark.parametrize("known", ["not_in_v1", "in_v1_without_the_donation", "in_v1_with_the_donation"])
def test_an_unposted_donation_blocks_until_it_is_posted(clean, known):
    sid = _creator()
    slug, (did, pid) = _slug(sid), _paid(sid)
    v1 = _v1({clean[0]: [clean[1]], **({} if known == "not_in_v1" else
                                       {slug: [pid] if known == "in_v1_with_the_donation" else []})})
    report = _run(v1)
    assert not report["ok"] and not report["v2_ledger"]["complete"]
    assert _states(report, slug) == {"not_posted": (False, [did])}
    assert _row(report, slug)["class"] == "unclassified" and slug not in report["v2_ledger"]["zero_creators"]
    assert slug in [b["creator"] for b in report["blocked"]]
    assert {c["class"] for c in report["one_system"] if c["creator"] == slug} <= {"unclassified"}

    assert _post(did) == "recognized"
    report = _run(v1)
    assert report["v2_ledger"]["complete"] and _states(report, slug) == {}
    assert report["ok"] is (known == "in_v1_with_the_donation")  # otherwise the donation is in one system only


def test_a_creator_without_donations_is_a_genuine_zero(clean):
    both, v2_only = _slug(_creator()), _slug(_creator())
    report = _run(_v1({clean[0]: [clean[1]], both: []}))
    assert report["ok"] and _row(report, both)["class"] == "exact_match"
    assert _row(report, v2_only)["class"] == "one_system_idle"
    assert {both, v2_only} <= set(report["v2_ledger"]["zero_creators"]) and report["v2_ledger"]["complete"]


def test_an_imported_donation_is_not_missing_but_ambiguous_provenance_is(clean):
    imported, ambiguous = _creator(), _creator()
    _paid(imported, provenance="imported")
    did, _ = _paid(ambiguous, provenance="none")
    report = _run(_v1({clean[0]: [clean[1]]}))
    assert _states(report, _slug(imported)) == {}
    assert _states(report, _slug(ambiguous)) == {"outside_poster_scope": (False, [did])} and not report["ok"]


# ── Stripe: never compared with V1, but never missing in silence either ─────

def test_an_unposted_stripe_donation_blocks_and_a_posted_one_is_no_zero(clean):
    sid = _creator()
    slug, did = _slug(sid), _stripe_paid(sid, rate_id=_rate())
    v1 = _v1({clean[0]: [clean[1]]})
    report = _run(v1)
    assert not report["ok"] and _states(report, slug) == {"not_posted": (False, [did])}
    assert _row(report, slug)["class"] == "unclassified" and slug not in report["v2_ledger"]["zero_creators"]

    assert _spost(did) == "recognized"
    report = _run(v1)
    assert report["ok"] and report["v2_ledger"]["complete"] and slug not in report["v2_ledger"]["zero_creators"]


@pytest.mark.parametrize("posted", [("stripe", "razorpay"), ("razorpay",), ("stripe",), ()])
def test_a_creator_with_both_gateways_reports_exactly_the_missing_one(clean, posted):
    sid = _creator()
    slug, (razorpay, pid), stripe_did = _slug(sid), _paid(sid), _stripe_paid(sid, rate_id=_rate())
    missing = {"razorpay": razorpay, "stripe": stripe_did}
    for provider in posted:
        assert {"razorpay": _post, "stripe": _spost}[provider](missing.pop(provider)) == "recognized"
    report = _run(_v1({clean[0]: [clean[1]], slug: [pid]}))
    assert [(p["provider"], p["state"], p["complete"], p["count"], p["donations"])
            for p in report["v2_ledger"]["postings"] if p["creator"] == slug] == [
        (provider, "not_posted", False, 1, [did]) for provider, did in sorted(missing.items())]
    assert report["ok"] is report["v2_ledger"]["complete"] is (not missing)
    assert {f"incomplete V2 ledger data: 1 {provider} donation(s) not_posted" for provider in missing} == {
        reason for reason in _row(report, slug)["reasons"] if reason.startswith("incomplete")}
    assert slug not in report["v2_ledger"]["zero_creators"]


def test_a_stripe_donation_no_poster_takes_blocks(clean):
    sid = _creator()
    did = _stripe_paid(sid, rate_id=_rate(), intent=False)
    report = _run(_v1({clean[0]: [clean[1]]}))
    assert not report["ok"] and _states(report, _slug(sid)) == {"outside_poster_scope": (False, [did])}


def test_a_stripe_reversal_the_ledger_has_not_followed_blocks(sapp, clean):  # noqa: F811
    slug = "authtest-shadow-stripe"
    did, pi, _ = paid(sapp, slug)
    v1 = _v1({clean[0]: [clean[1]]})
    assert _spost(did) == "recognized" and _run(v1)["ok"]
    send(sapp, "refund.updated", refund(pi, ref(), "succeeded", amount=10000))
    report = _run(v1)
    assert not report["ok"] and _states(report, slug) == {"reversal_behind": (False, [did])}
    assert _spost(did) == "reversed"
    report = _run(v1)
    assert report["ok"] and slug in report["v2_ledger"]["zero_creators"]  # refunded in full: a real zero


# ── the other posting states ────────────────────────────────────────────────

def test_a_reversal_the_ledger_has_not_followed_is_incomplete(clean):
    sid = _creator()
    slug, (did, pid) = _slug(sid), _paid(sid)
    assert _post(did) == "recognized"
    _evidence(did, pid, "refund", _ref("refund"), "processed", 10000)
    _settle(did)
    report = _run(_v1({clean[0]: [clean[1]]}))
    assert _states(report, slug) == {"reversal_behind": (False, [did])} and not report["ok"]
    assert _post(did) == "reversed"
    report = _run(_v1({clean[0]: [clean[1]]}))
    assert _states(report, slug) == {} and slug in report["v2_ledger"]["zero_creators"]  # refunded in full: a real zero


def test_a_held_donation_is_complete_only_when_the_ledger_equals_what_accounting_applied(clean):
    v1 = _v1({clean[0]: [clean[1]]})
    sid = _creator()
    slug, (did, pid) = _slug(sid), _paid(sid)
    assert _post(did) == "recognized"
    assert _apply(did, None, hold="H-CONFLICT") == "hold"
    assert _states(_run(v1), slug) == {"held": (True, [did])}

    other = _creator()
    did, pid = _paid(other)
    assert _post(did) == "recognized"
    _evidence(did, pid, "refund", _ref("refund"), "processed", 4000)
    _settle(did)  # applied, not mirrored yet
    assert _apply(did, None, hold="H-CONFLICT") == "hold" and _post(did) == "held"
    report = _run(v1)
    assert _states(report, _slug(other)) == {"held_behind": (False, [did])} and not report["ok"]


# ── every creator, one snapshot, read only ──────────────────────────────────

def test_every_v2_creator_is_in_the_report(clean):
    active, suspended, pending = _creator(), _creator(), _creator()
    with fixture_db() as conn:
        for sid, status in ((suspended, "suspended"), (pending, "pending")):
            conn.execute("UPDATE public.streamers SET status = %s WHERE id = %s", (status, sid))
        every = [r[0] for r in conn.execute("SELECT streamer_slug FROM public.streamers")]
    report = _run(_v1({clean[0]: [clean[1]]}))
    assert len(every) >= 4 and sorted(c["creator"] for c in report["creators"]) == sorted(every)
    assert _row(report, _slug(active))["class"] == "one_system_idle"


@pytest.mark.parametrize("after", [1, 2, 3])
def test_a_donation_posted_between_the_reads_is_seen_by_none_of_them(clean, after):
    """A second session posts and commits after the n-th of the four reads."""
    sid = _creator()
    slug, (did, pid) = _slug(sid), _paid(sid)
    v1, reads = _v1({clean[0]: [clean[1]], slug: [pid]}), []

    class Posting(psycopg.Cursor):
        def execute(self, query, params=None, **kw):
            out = super().execute(query, params, **kw)
            if "SET TRANSACTION" not in str(query):
                reads.append(query)
                if len(reads) == after:
                    assert _post(did) == "recognized"
            return out

    with db("hyperchat_readonly") as conn:
        conn.cursor_factory = Posting
        during = _run(v1, conn)
    assert len(reads) == 4
    assert _states(during, slug) == {"not_posted": (False, [did])} and not during["ok"]
    (period,) = [p for p in during["periods"] if p["creator"] == slug]
    assert period["donations"][0]["reason"] == "absent in the V2 ledger"
    assert _run(v1)["ok"]


def _all_rows() -> dict[str, tuple]:
    """(rows, digest) of every table in the database."""
    with fixture_db() as conn:
        tables = [r[0] for r in conn.execute("SELECT c.relname FROM pg_class c WHERE c.relkind IN ('r', 'p') AND "
                                             "c.relnamespace = 'public'::regnamespace ORDER BY 1")]
        return {t: conn.execute(sql.SQL("SELECT count(*), md5(COALESCE(string_agg(x::text, '|' ORDER BY x::text), '')) "
                                        "FROM public.{} x").format(sql.Identifier(t))).fetchone() for t in tables}


def test_a_run_changes_no_row_of_any_table(clean):
    sid = _creator()
    _paid(sid)
    before = _all_rows()
    assert before["ledger_entries"][0] and before["donations"][0] >= 2
    assert not _run(_v1({clean[0]: [clean[1]]}))["ok"]
    assert _all_rows() == before


def test_a_write_inside_the_runs_transaction_is_refused(clean, monkeypatch):
    """Even for the owner, who may write: the transaction itself is read only."""
    monkeypatch.setattr(shadow, "V2_CREATORS", "UPDATE public.streamers SET streamer_name = 'x' RETURNING streamer_slug")
    with fixture_db() as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        _run(_v1({clean[0]: [clean[1]]}), conn)


# ── the command ─────────────────────────────────────────────────────────────

def _main(tmp_path, v1) -> int:
    _write(tmp_path, v1)
    (tmp_path / "owner.json").write_text(json.dumps(OWNER), encoding="utf-8")
    return shadow.main(["--export", str(tmp_path), "--owner-inputs", str(tmp_path / "owner.json")])


def test_the_command_exits_1_while_a_donation_is_missing_and_0_once_it_is_posted(clean, tmp_path, capsys):
    sid = _creator()
    did, pid = _paid(sid)
    v1 = _v1({clean[0]: [clean[1]], _slug(sid): [pid]})
    assert _main(tmp_path, v1) == 1
    report = json.loads(capsys.readouterr().out)
    assert did in json.dumps(report["v2_ledger"]) and "Fan" not in json.dumps(report)  # ids, never the donor
    assert _post(did) == "recognized" and _main(tmp_path, v1) == 0


@pytest.mark.parametrize("read", ["V2_ROWS", "V2_CREATORS", "V2_NOT_POSTED"])
def test_a_database_error_in_any_read_ends_the_run_without_a_report(clean, tmp_path, capsys, monkeypatch, read):
    monkeypatch.setattr(shadow, read, "SELECT 1 / 0 AS x")
    assert _main(tmp_path, _v1({clean[0]: [clean[1]]})) == 2
    out = capsys.readouterr()
    assert out.out == "" and "DivisionByZero 22012" in out.err and "nothing was compared" in out.err
