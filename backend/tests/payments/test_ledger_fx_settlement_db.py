"""A1 core (migration 0098) on PostgreSQL: settlement FX at the actual evidenced rate.

A recognized non-INR donation is unsettled (ledger_fx_unsettled, both gateways) until its ledger_fx_settlements record
exists; the record marks it settled, a zero difference included, and an fx_settlement_adjustment entry is written only
for a non-zero difference. Razorpay evidence is #345's settled INR payment line (its GROSS: fees and tax never count as
FX); Stripe waits for M-A4's record. One record per donation: the same values again are a no-op, different values are
refused and alerted, never overwritten. The record alone moves no creator or platform figure: 0122's own step does.

Settlement lines are TEST-ONLY fixtures imported through #345's real step-up path (its `importer` fixture); its own
cleanup removes them after each test, and this module's removes the FX records first (they reference the lines)."""

import re
import threading

import psycopg
import pytest

from tests.integration import db, fixture_db, make_donation, requires_db
from tests.payments.receipt_standin import test_only_receipts_count_as_verified  # noqa: F401 (the fixture)
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import ROLES, _post
from tests.payments.test_ledger_settlement_db import (_clean, _line, _matches, _ref, _synced,  # noqa: F401 (fixtures)
                                                     importer)
from tests.payments.test_ledger_stripe_db import _rate, _spost, _stripe_paid
from tests.stepup.test_stepup_db import verifier  # noqa: F401 (importer's fixture)

# the receipts of these tests count as verified (TEST-ONLY); without that: test_ledger_fx_receipt_verified_db
pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active", "test_only_receipts_count_as_verified")]
SETTLE = "SELECT public.ledger_fx_settle(%s)"
UNSETTLED = "SELECT o_donation_id::text FROM public.ledger_fx_unsettled(%s, now() + interval '1 minute')"
FUNCTIONS = ("public.ledger_fx_settle(uuid)", "public.ledger_fx_settle_pending(integer)",
             "public.ledger_fx_unsettled(uuid, timestamp with time zone)")
PROVISIONAL = 890740  # 100.00 USD at 89.074


@pytest.fixture(autouse=True)
def _clean_fx(_clean):  # noqa: F811 (set up after #345's cleanup, so torn down before it)
    _limit(500)
    yield
    _limit(None)
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_fx_settlements DISABLE TRIGGER ledger_fx_settlements_append_only")
        conn.execute("DELETE FROM public.ledger_fx_settlements")
        conn.execute("ALTER TABLE public.ledger_fx_settlements ENABLE TRIGGER ledger_fx_settlements_append_only")


def _limit(bp: int | None) -> None:
    """The owner's recorded limit (basis points around the recorded rate), the switch staying off; None: none recorded."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_fx_shares_switch DISABLE TRIGGER ledger_fx_shares_switch_append_only")
        conn.execute("DELETE FROM public.ledger_fx_shares_switch")
        conn.execute("ALTER TABLE public.ledger_fx_shares_switch ENABLE TRIGGER ledger_fx_shares_switch_append_only")
        if bp is not None:
            conn.execute("SELECT public.ledger_set_fx_shares(false, %s, 'authtest-operator', 'authtest-reference', "
                         "'test only: limit')", (bp,))


def _rzp_usd(sid: str, amount: str = "100", rate: str = "89.074", post: bool = True) -> tuple[str, str]:
    """A paid V2 Razorpay donation in USD with its checkout rate (0056's binding), posted by the real ledger poster
    unless post=False."""
    from decimal import ROUND_HALF_UP, Decimal
    import secrets
    inr = (Decimal(amount) * Decimal(rate)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    did = make_donation(sid, inr, payment="pending", currency="USD", amount=Decimal(amount))
    pid = "pay_TESTledg" + secrets.token_hex(5)
    with fixture_db() as conn:
        conn.execute("UPDATE public.donations SET payment_account = 'primary', provider_order_id = %s, "
                     "exchange_rate_inr = %s WHERE id = %s", ("order_TESTledg" + secrets.token_hex(5), rate, did))
        conn.execute("UPDATE public.donations SET payment_status = 'success', provider_payment_id = %s, "
                     "moderation_status = 'approved' WHERE id = %s", (pid, did))
    assert not post or _post(did) == "recognized"
    return did, pid


def _settle(did: str) -> str:
    with fixture_db() as conn:
        return conn.execute(SETTLE, (did,)).fetchone()[0]


def _unsettled(sid: str) -> list[str]:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute(UNSETTLED, (sid,)).fetchall()]


def _record(did: str) -> tuple | None:
    with db("hyperchat_readonly") as conn:  # the readonly role reads the record (and nothing writes it but the owner)
        return conn.execute("SELECT provider, currency, amount_minor, provisional_inr_paise, provisional_rate::text, "
                            "settled_inr_paise, actual_rate::text, difference_paise, evidence_kind, evidence_ref "
                            "FROM public.ledger_fx_settlements WHERE donation_id = %s", (did,)).fetchone()


def _fx_entries(did: str) -> list[tuple]:
    with fixture_db() as conn:
        return conn.execute("SELECT amount_minor, amount_inr_paise, component, source_version = (SELECT id FROM "
                            "public.ledger_fx_settlements WHERE donation_id = %s) FROM public.ledger_entries "
                            "WHERE donation_id = %s AND entry_kind = 'fx_settlement_adjustment'", (did, did)).fetchall()


def _alerts(did: str) -> list[str]:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT message FROM public.system_alerts WHERE context ->> 'kind' = "
                                           "'fx_settlement_conflict' AND context ->> 'donation_id' = %s "
                                           "ORDER BY created_at, id", (did,))]  # the id is random


def _a_day_later(did: str) -> None:
    """As if a day had passed since this donation's alert: 0122 writes it when the evidence is stored, so the walker, which
    skips a donation alerted in the last day, has nothing left to say on the same day."""
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.system_alerts WHERE context ->> 'kind' = 'fx_settlement_conflict' "
                     "AND context ->> 'donation_id' = %s", (did,))


def _figures(sid: str) -> tuple:
    with fixture_db() as conn:
        return conn.execute("SELECT * FROM public.ledger_payout_figures(%s, now() + interval '1 minute')",
                            (sid,)).fetchall()


def _settled_line(importer, pid: str, gross: int, *, fee: int = 2000, tax: int = 360, settled=True):  # noqa: F811
    setl, line = _ref("setl_TEST"), _ref("pay_")
    result = _synced([_line(line, pid, gross, fee=fee, tax=tax, settlement=setl, settled=settled, on_hold=False)])
    assert result["result"] == "applied", result
    return setl, {_matches(line)[-1][0]: 1}


# ── least privilege ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", [r for r in ROLES if r != "public"])
def test_no_runtime_role_settles_or_writes_and_only_readonly_reads(role):
    with fixture_db() as conn:
        for f in FUNCTIONS:
            assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, f)).fetchone()[0] is False
        rights = conn.execute("SELECT has_table_privilege(%s, 'public.ledger_fx_settlements', 'SELECT'), "
                              "has_table_privilege(%s, 'public.ledger_fx_settlements', "
                              "'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')", (role, role)).fetchone()
    assert rights == (role == "hyperchat_readonly", False)


def test_public_executes_nothing_and_the_functions_pin_the_secure_search_path():
    with fixture_db() as conn:
        assert not any(conn.execute("SELECT has_function_privilege('public', %s, 'EXECUTE')", (f,)).fetchone()[0]
                       for f in FUNCTIONS)
        rows = conn.execute("SELECT prosecdef, proconfig FROM pg_proc WHERE oid = ANY(%s::regprocedure[]) "
                            "ORDER BY proname", (list(FUNCTIONS),)).fetchall()
    assert rows == [(True, ["search_path=pg_catalog, pg_temp"]), (True, ["search_path=pg_catalog, pg_temp"]),
                    (False, ["search_path=pg_catalog, pg_temp"])]  # settle, settle_pending (definers), unsettled


def test_the_record_is_append_only_for_the_owner_too(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _settle(did) == "settled"
    for sql in ("UPDATE public.ledger_fx_settlements SET settled_inr_paise = 1", "DELETE FROM public.ledger_fx_settlements",
                "TRUNCATE public.ledger_fx_settlements CASCADE"):
        with fixture_db() as conn, pytest.raises(psycopg.errors.InsufficientPrivilege, match="append-only"):
            conn.execute(sql)
    # 0122's records reference this one, so a plain TRUNCATE is refused even before the trigger
    with fixture_db() as conn, pytest.raises(psycopg.errors.FeatureNotSupported, match="foreign key"):
        conn.execute("TRUNCATE public.ledger_fx_settlements")


# ── a Razorpay non-INR donation: unsettled, then settled; positive, negative, zero ──

@pytest.mark.parametrize("gross,diff", [(891500, 760), (889900, -840)])
def test_a_razorpay_usd_donation_is_unsettled_until_its_record_and_posts_one_signed_fx_entry(importer, gross, diff):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    assert _unsettled(sid) == [did]  # K2: Razorpay non-INR is visible, not only Stripe
    assert _settle(did) == "awaiting_evidence"
    setl, classes = _settled_line(importer, pid, gross)
    assert classes == {"fx_difference": 1}
    assert _settle(did) == "settled"
    assert _record(did) == ("razorpay", "USD", 10000, PROVISIONAL, "89.074000", gross,
                            f"{gross / 10000:.8f}", diff, "razorpay_settlement_line", setl)
    assert _fx_entries(did) == [(0, diff, "fx", True)]
    assert _unsettled(sid) == []


def test_a_zero_difference_is_settled_by_the_record_alone(importer):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    _, classes = _settled_line(importer, pid, PROVISIONAL)
    assert classes == {"exact": 1}
    assert _settle(did) == "settled_zero"
    assert _record(did)[5:8] == (PROVISIONAL, "89.07400000", 0)
    assert _fx_entries(did) == []  # 0083's amount_inr_paise <> 0 CHECK is untouched (K1)
    assert _unsettled(sid) == []


def test_fees_and_tax_are_never_booked_as_fx(importer):  # noqa: F811
    """The settled INR is the line's gross: a large fee changes the line's net, never the FX difference."""
    sid = _creator()
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500, fee=25000, tax=4500)  # net 862000
    assert _settle(did) == "settled"
    assert _record(did)[5] == 891500 and _fx_entries(did) == [(0, 760, "fx", True)]


def test_a_line_the_provider_has_not_settled_is_not_evidence(importer):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    _, classes = _settled_line(importer, pid, 891500, settled=False)
    assert classes == {"pending": 1}
    assert _settle(did) == "awaiting_evidence" and _record(did) is None and _unsettled(sid) == [did]


# ── idempotency, conflicts, concurrency ─────────────────────────────────────────

def test_a_re_record_with_the_same_values_is_a_no_op(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    rows = [_line(_ref("pay_"), pid, 891500, fee=2000, tax=360, settlement=_ref("setl_TEST"), on_hold=False)]
    assert _synced(rows)["result"] == "applied" and _settle(did) == "settled"
    assert _synced(rows, receipt=False)["result"] == "already_applied"  # the same settlement, read again
    assert _settle(did) == "already_settled" and _settle(did) == "already_settled"
    assert len(_fx_entries(did)) == 1 and _alerts(did) == []


@pytest.mark.parametrize("recorded", [False, True])
def test_the_same_amount_in_a_second_settlement_is_refused_and_alerted(importer, recorded):  # noqa: F811
    """Owner 2026-12-23: stop and alert "even if their amounts match". 0098 counted the two lines as one."""
    sid = _creator()
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500)
    if recorded:
        assert _settle(did) == "settled"
    before = _record(did), _fx_entries(did)
    _settled_line(importer, pid, 891500)
    assert _settle(did) == _settle(did) == "refused_duplicate_evidence"
    assert (_record(did), _fx_entries(did)) == before and (_record(did) is not None) == recorded
    assert _alerts(did) == ["refused_duplicate_evidence"]


def test_different_values_after_settlement_are_refused_alerted_and_never_overwritten(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _settle(did) == "settled"
    before = _record(did)
    _settled_line(importer, pid, 891000)
    assert _settle(did) == "refused_conflict"
    assert _record(did) == before and _fx_entries(did) == [(0, 760, "fx", True)]
    assert _alerts(did) == ["refused_conflict"]
    assert _settle(did) == "refused_conflict" and _alerts(did) == ["refused_conflict"]  # once per day, still refused


def test_two_settled_lines_that_disagree_settle_nothing_and_alert(importer):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    _settled_line(importer, pid, 891500)
    _settled_line(importer, pid, 891000)
    assert _settle(did) == "refused_evidence_conflict"
    assert _record(did) is None and _fx_entries(did) == [] and _unsettled(sid) == [did]
    assert _alerts(did) == ["refused_evidence_conflict"]
    assert _settle(did) == "refused_evidence_conflict" and _alerts(did) == ["refused_evidence_conflict"]  # each pass


def test_two_concurrent_writers_settle_once(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    start, out, errors = threading.Barrier(2), [], []

    def run():
        try:
            start.wait(timeout=10)
            out.append(_settle(did))
        except Exception as exc:  # noqa: BLE001 (asserted below)
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == [] and sorted(out) == ["already_settled", "settled"]
    assert len(_fx_entries(did)) == 1


def test_the_pending_walker_settles_evidenced_donations_once(importer):  # noqa: F811
    sid = _creator()
    (a, pa), (b, _) = _rzp_usd(sid), _rzp_usd(sid)
    _settled_line(importer, pa, 891500)
    with fixture_db() as conn:
        counts = conn.execute("SELECT public.ledger_fx_settle_pending(1000)").fetchone()[0]
        assert counts.get("settled", 0) >= 1
        assert conn.execute("SELECT public.ledger_fx_settle_pending(1000)").fetchone()[0].get("settled", 0) == 0
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute("SELECT public.ledger_fx_settle_pending(0)")
    assert _record(a) is not None and _record(b) is None and _unsettled(sid) == [b]


# ── scope: Stripe waits for M-A4, INR and unknown donations ─────────────────────

def test_a_stripe_donation_stays_unsettled_until_its_international_settlement_record(importer):  # noqa: F811
    sid = _creator()
    did = _stripe_paid(sid, rate_id=_rate("89.074"))
    assert _spost(did) == "recognized"
    assert _unsettled(sid) == [did]
    assert _settle(did) == "awaiting_settlement_record"
    assert _record(did) is None and _unsettled(sid) == [did]


def test_inr_and_unrecognized_donations_are_not_settled():
    sid = _creator()
    inr = make_donation(sid, 100)
    with fixture_db() as conn:
        assert conn.execute(SETTLE, (inr,)).fetchone()[0] == "not_recognized"
        with pytest.raises(psycopg.errors.InvalidParameterValue):
            conn.execute(SETTLE, (None,))


# ── the record alone changes no creator surface or share (0122 moves the shares, test_ledger_fx_shares_db) ──────────────────

def test_settlement_moves_no_creator_or_platform_figure_and_no_donation_amount(importer):  # noqa: F811
    sid = _creator()
    did, pid = _rzp_usd(sid)
    with fixture_db() as conn:
        donation = conn.execute("SELECT amount, currency, amount_inr FROM public.donations WHERE id = %s",
                                (did,)).fetchone()
        components = conn.execute("SELECT component, sum(amount_inr_paise) FROM public.ledger_entries "
                                  "WHERE donation_id = %s GROUP BY component ORDER BY component", (did,)).fetchall()
    figures = _figures(sid)
    _settled_line(importer, pid, 889900)
    assert _settle(did) == "settled"
    with fixture_db() as conn:
        assert conn.execute("SELECT amount, currency, amount_inr FROM public.donations WHERE id = %s",
                            (did,)).fetchone() == donation
        after = conn.execute("SELECT component, sum(amount_inr_paise) FROM public.ledger_entries "
                             "WHERE donation_id = %s AND component <> 'fx' GROUP BY component ORDER BY component",
                             (did,)).fetchall()
    assert after == components and _figures(sid) == figures


# test_ledger_settlement_db's guard lets these two read settlement evidence because they write FX settlement records
# only. Pinned on the live bodies, so a later edit that reaches a payout fails here.
_FX_WRITERS = ("ledger_fx_settle(uuid)", "ledger_fx_settle_pending(integer)")
_FX_RULES = ("ledger_fx_line_usable(bigint)", "ledger_fx_settlement_usable(bigint)",  # 0122: they answer, never write
             "ledger_fx_rate_state(bigint,bigint)", "ledger_settlement_confirmed(bigint)",
             "ledger_settlement_receipt_verified(bigint)", "ledger_fx_evidence_state(uuid)",
             "ledger_settlement_ready(text,boolean,boolean,text)")
_FX_WRITES = {"ledger_fx_settlements", "ledger_entries", "system_alerts"}  # the record, its fx entry, its alert


def test_the_fx_settlement_writers_touch_no_payout_table_rule_or_function():
    with fixture_db() as conn:
        bodies = {f: conn.execute("SELECT prosrc FROM pg_proc WHERE oid = %s::regprocedure",
                                  (f"public.{f}",)).fetchone()[0] for f in _FX_WRITERS + _FX_RULES}
    for name, body in bodies.items():
        switch = "public.ledger_fx_shares_switch"  # the one table named "share" they may read: the owner's limit
        assert body.count(switch) == (1 if name == "ledger_fx_rate_state(bigint,bigint)" else 0), name
        assert not re.search(r"payout|holdback|carry_forward|ledger_adjust|share", body.replace(switch, ""), re.I), name
        assert not re.search(r"\b(UPDATE|DELETE|TRUNCATE|MERGE|COPY)\b", body, re.I), name
        assert not re.search(r"\bEXECUTE\b", body, re.I), name  # no dynamic SQL that could hide a call
        inserts = re.findall(r"INSERT\s+INTO\s+(\S+)", body, re.I)
        assert {t.removeprefix("public.") for t in inserts} <= _FX_WRITES, (name, inserts)
        assert all(t.startswith("public.") for t in inserts), (name, inserts)
        calls = set(re.findall(r"public\.(\w+)\s*\(", re.sub(r"INSERT\s+INTO\s+public\.\w+", "", body, flags=re.I)))
        # pg_catalog only, plus the walker's call of settle and the rules above, held to the same guard
        assert calls <= {"ledger_fx_settle", *(r.split("(")[0] for r in _FX_RULES)}, (name, calls)
        assert name in _FX_WRITERS or not inserts, (name, inserts)
    entry = re.search(r"INSERT\s+INTO\s+public\.ledger_entries.*?;", bodies["ledger_fx_settle(uuid)"], re.S | re.I)
    assert "'fx_settlement_adjustment'" in entry.group(0) and "'fx'" in entry.group(0)  # its one ledger row: the fx kind


# ── review round 1: current-match evidence, no starvation, drift alerts, a concurrent reversal ──

def _walk(n: int) -> dict:
    with fixture_db() as conn:
        return conn.execute("SELECT public.ledger_fx_settle_pending(%s)", (n,)).fetchone()[0]


def _current_match(did: str) -> tuple:
    """(line, newest match id of that line, its class) for the donation's one settlement line."""
    with fixture_db() as conn:
        return conn.execute("SELECT m.line_id, (SELECT max(n.id) FROM public.ledger_settlement_matches n "
                            "WHERE n.line_id = m.line_id), m.class FROM public.ledger_settlement_matches m "
                            "WHERE m.donation_id = %s ORDER BY m.id DESC LIMIT 1", (did,)).fetchone()


def _rematch(did: str, cls: str) -> int:
    """A later 0094 rematch of the donation's line, inserted as the owner exactly as ledger_settlement_rematch writes
    it: 'pending' (the line is no longer settled), 'unmatched' (no donation) or a fresh copy of its settled match."""
    with fixture_db() as conn:
        m = conn.execute("SELECT line_id, class, ledger_entry_id, expected_inr_paise, settled_inr_paise, diff_paise "
                         "FROM public.ledger_settlement_matches WHERE donation_id = %s AND class IN "
                         "('exact', 'fx_difference') ORDER BY id DESC LIMIT 1", (did,)).fetchone()
        row = {"pending": (m[0], "pending", did, m[2], m[3], None, None),
               "unmatched": (m[0], "unmatched", None, None, None, None, None),
               "settled": (m[0], m[1], did, m[2], m[3], m[4], m[5])}[cls]
        return conn.execute("INSERT INTO public.ledger_settlement_matches (line_id, class, donation_id, ledger_entry_id, "
                            "expected_inr_paise, settled_inr_paise, diff_paise) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                            "RETURNING id", row).fetchone()[0]


def _cited(did: str) -> int:
    with fixture_db() as conn:
        return conn.execute("SELECT evidence_match_id FROM public.ledger_fx_settlements WHERE donation_id = %s",
                            (did,)).fetchone()[0]


def test_the_walker_is_not_starved_by_donations_that_cannot_settle(importer):  # noqa: F811
    """Two donations that can never settle sit at the lowest ids: one whose two settled lines disagree
    (refused_evidence_conflict) and one whose line went back to pending (awaiting_evidence). A walker of max 1 still
    settles the next donation, and the conflicting one is alerted once and then skipped for the day."""
    sid = _creator()
    (stuck, ps), (pending, pp), (ok, po) = _rzp_usd(sid), _rzp_usd(sid), _rzp_usd(sid)
    twice, pt = _rzp_usd(sid)
    _settled_line(importer, ps, 891500)
    _settled_line(importer, ps, 891000)
    _settled_line(importer, pp, 891500)
    _rematch(pending, "pending")
    _settled_line(importer, po, 891500)
    assert _alerts(stuck) == ["refused_evidence_conflict"]  # already, by the import itself
    _a_day_later(stuck)
    assert _walk(1) == {"settled": 1, "refused_evidence_conflict": 1}
    assert _record(ok) is not None and _record(stuck) is None and _record(pending) is None
    assert _alerts(stuck) == ["refused_evidence_conflict"] and _alerts(pending) == []
    assert _walk(1) == {}  # nothing left to settle; the alerted conflict waits for its next day
    for _ in range(2):
        _settled_line(importer, pt, 891500)
    assert _alerts(twice) == ["refused_duplicate_evidence"]
    _a_day_later(twice)
    assert _walk(1) == {"refused_duplicate_evidence": 1} and _walk(1) == {}  # reported once a day as well
    assert _alerts(twice) == ["refused_duplicate_evidence"]
    assert sorted(_unsettled(sid)) == sorted([stuck, pending, twice])


def test_the_record_cites_the_current_match_it_settled_on_never_an_older_or_another_one(importer):  # noqa: F811
    """Evidence is the line's NEWEST match, filtered after "newest per line": a line rematched to 'unmatched' is no
    evidence even though an older exact match for this donation exists; once settled again, the record cites exactly
    the newest match, the one settle read."""
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    _rematch(did, "unmatched")
    assert _settle(did) == "awaiting_evidence" and _record(did) is None
    newest = _rematch(did, "settled")
    assert _settle(did) == "settled"
    line, last, cls = _current_match(did)
    assert _cited(did) == newest == last and cls in ("exact", "fx_difference")
    with fixture_db() as conn:  # one read of the matches, in one statement: no second lookup of the cited match
        body = conn.execute("SELECT prosrc FROM pg_proc WHERE oid = 'public.ledger_fx_settle(uuid)'::regprocedure"
                            ).fetchone()[0]
    assert len(re.findall(r"public\.ledger_settlement_matches\b", body)) == 2  # the newest-per-line read and its lines


def test_drift_after_settlement_is_alerted_by_the_walker_and_never_overwrites(importer):  # noqa: F811
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    assert _walk(1000).get("settled", 0) >= 1
    before, entries = _record(did), _fx_entries(did)
    _settled_line(importer, pid, 891000)  # a later settlement file settles the same payment at a different gross
    assert _alerts(did) == ["refused_conflict"]  # already, by the import itself
    _a_day_later(did)
    assert _walk(1000).get("refused_conflict") == 1
    assert _alerts(did) == ["refused_conflict"] and _record(did) == before and _fx_entries(did) == entries
    assert "refused_conflict" not in _walk(1000) and _alerts(did) == ["refused_conflict"]  # once per day


def test_settle_and_a_concurrent_poster_reversal_serialise_on_the_ledger_lock(importer):  # noqa: F811
    """0067's per-donation lock orders the FX settle and the poster's reversal of a USD refund: both complete, the
    settlement writes one record and one fx entry, the reversal is posted, and neither errors."""
    from tests.payments.test_ledger_db import _refund
    did, pid = _rzp_usd(_creator())
    _settled_line(importer, pid, 891500)
    _refund(did, pid, 2500, [], currency="USD")
    start, out, errors = threading.Barrier(2), {}, []

    def run(name, call):
        try:
            start.wait(timeout=10)
            out[name] = call()
        except Exception as exc:  # noqa: BLE001 (asserted below)
            errors.append(exc)

    threads = [threading.Thread(target=run, args=("settle", lambda: _settle(did))),
               threading.Thread(target=run, args=("reverse", lambda: _post(did)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert errors == [] and out == {"settle": "settled", "reverse": "reversed"}
    assert _fx_entries(did) == [(0, 760, "fx", True)]
    with fixture_db() as conn:
        kinds = {r[0] for r in conn.execute("SELECT entry_kind FROM public.ledger_entries WHERE donation_id = %s",
                                            (did,))}
    assert "component_reversal" in kinds
