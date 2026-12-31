"""Ledger item 5 (migrations 0094 and 0124) on PostgreSQL: settlement records as SHADOW EVIDENCE. A file is accepted whole or not at
all, with a step-up grant even in draft; lines are matched to the ledger and to 0083's FX rows only once the provider says
they are settled; matches are append-only and the newest governs; the BANK RECEIPT is a separate record reconciled against
the provider's net; a dry run writes nothing; nothing in the ledger, the payout rules or the figures changes, and no payout
function reads these tables. Since 0124 (Q-11) only the recorded owner account, with its own passkey, records any of it.

Every batch, line, receipt and match here is a TEST-ONLY fixture (provider ids pay_TESTledg... / pi_TEST...), removed after
each test; the donations are owner fixtures posted by the real ledger posters."""

import hashlib
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from app.routers.ledger_settlements import ReceiptDocument, documents_sha256
from tests.integration import acting_admin, db, fixture_db, requires_db
from tests.payments.safeguard_standin import PAYOUT, safeguards_present
from tests.payments.test_accounting_db import _creator
from tests.payments.test_ledger_db import LEDGER, ROLES, _check, _paid_in, _post, as_role
from tests.payments.test_ledger_stripe_db import _rate, _spost, _stripe_paid
from tests.payments.test_payout_batches_db import forget_approvers, record_approver
from tests.stepup.session_recheck import CASES, Op
from tests.stepup.test_stepup_db import enrolled, grant, verifier  # noqa: F401 (verifier: the fixture)

pytestmark = [requires_db, pytest.mark.usefixtures("env", "accounting_active")]
ACTION = "ledger.settlement.import"
RECEIPT_ACTION = "ledger.settlement.receipt"
RECORD = "SELECT public.ledger_settlement_receipt_record(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
CORE = ("ledger_settlement_matches", "ledger_settlement_lines", "ledger_settlements", "ledger_settlement_batches")
DELETE_ORDER = ("ledger_settlement_reconciliations", "ledger_settlement_documents", "ledger_settlement_receipts",
                "ledger_settlement_matches",
                "ledger_settlement_line_states", "ledger_settlement_lines", "ledger_settlement_states",
                "ledger_settlements", "ledger_settlement_batches")
TRANSFER_TABLES = ("ledger_settlement_transfers", "ledger_settlement_transfer_payouts",  # 0124, closed (gate P-14)
                   "ledger_settlement_transfer_deductions", "ledger_settlement_transfer_retentions",
                   "ledger_settlement_retention_classes", "ledger_settlement_documents")
SYNCED = ("ledger_settlement_discrepancies", "ledger_settlement_sync_runs", "ledger_settlement_sync_switches")
TABLES = tuple(dict.fromkeys((*DELETE_ORDER, *TRANSFER_TABLES, "ledger_settlement_policy")))
APP_FUNCTIONS = {"public.ledger_settlement_import(text, text, text, bigint, text, text, jsonb)",
                 "public.ledger_settlement_preview(uuid, text, text, jsonb)",
                 "public.ledger_settlement_batches_list()",
                 "public.ledger_settlement_receipt_record(text, text, text, text, text, bigint, date, text, text, bigint, "
                 "jsonb)",  # 0124: with the owner's passkey, through the API
                 "public.ledger_settlement_receipts_list()",
                 "public.ledger_settlement_transfer_preview(uuid, jsonb)",  # 0124: test_settlement_transfers_db
                 "public.ledger_settlement_transfer_record(jsonb)", "public.ledger_settlement_transfers_list()",
                 "public.ledger_settlement_reconciliations_list(text, boolean)"}
OWNER_FUNCTIONS = {"public.ledger_settlement_owner_grant(text, text, jsonb, text)",
                   "public.ledger_settlement_owner_guard()", "public.ledger_settlement_transfer_check(jsonb)",
                   "public.ledger_settlement_row_ok(jsonb)", "public.ledger_settlement_validate(text, jsonb)",
                   "public.ledger_settlement_diff(text, jsonb)",
                   "public.ledger_settlement_ready(text, boolean, boolean, text)",
                   "public.ledger_settlement_classify(text, text, text, text, bigint, boolean)",
                   "public.ledger_settlement_confirmed(bigint)",  # 0122
                   "public.ledger_settlement_receipt_verified(bigint)",  # 0122
                   "public.ledger_settlement_rematch(bigint, bigint[])",
                   "public.ledger_settlement_reconcile(text, text)",
                   "public.ledger_settlement_status(uuid, timestamp with time zone)"}
REFUSED = psycopg.errors.InsufficientPrivilege


def record_owner(uid: str) -> None:
    """The recorded owner account (0090's approver) from now on. 0123 accepts that row only once the payout safeguards are
    installed, so they count as installed for this one insert and as missing again afterwards. End with forget_approvers()."""
    with safeguards_present(PAYOUT):
        record_approver(uid)


@pytest.fixture(autouse=True)
def _clean():
    yield
    with fixture_db() as conn, conn.transaction():  # TEST-ONLY evidence goes after each test
        for t in SYNCED + DELETE_ORDER:
            conn.execute(f"ALTER TABLE public.{t} DISABLE TRIGGER {t}_append_only")
            conn.execute(f"DELETE FROM public.{t}")
            conn.execute(f"ALTER TABLE public.{t} ENABLE TRIGGER {t}_append_only")
        conn.execute("UPDATE public.ledger_settlement_policy SET receipt_grace_days = 3")
        conn.execute("DELETE FROM public.system_alerts WHERE source = 'settlement_sync'")  # _synced's discrepancies
    forget_approvers()


def _ref(prefix: str) -> str:
    return prefix + secrets.token_hex(4)


def _when(hours_ago: float = 1) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _line(ref: str, pid: str | None, gross: int, *, kind: str = "payment", settlement: str = "setl_TEST1",
          currency: str = "INR", fee: int = 0, tax: int = 0, utr: str | None = "UTRTEST1", settled=True, on_hold=False,
          status: str | None = None, when: str | None = None, fee_reported: bool = True, tax_reported: bool = True,
          **extra) -> dict:
    """A parsed row. By default the line is SETTLED an hour ago and not on hold; pass settled=False/None for a pending one,
    on_hold=None for a hold nobody stated (0122: not ready, except for a rupee donation through Razorpay)."""
    when = when or _when()
    return {"settlement_ref": settlement, "utr": utr, "line_ref": ref, "kind": kind, "provider_payment_id": pid,
            "currency": currency, "gross_minor": gross, "fee_minor": fee, "tax_minor": tax,
            "net_minor": gross - fee - tax, "fee_reported": fee_reported, "tax_reported": tax_reported,
            "customer_facing_minor": None, "customer_facing_currency": None,
            "exchange_rate": None, "occurred_at": when, "settled": settled, "on_hold": on_hold,
            "provider_status": status, "available_on": None, "settled_at": when if settled else None, **extra}


def _switch_on(conn, provider: str) -> None:
    """0156: a sync stores nothing for a provider that is off. A database before 0156 has no switch (test_settlement_history)."""
    if conn.execute("SELECT to_regclass('public.ledger_settlement_sync_switches') IS NOT NULL").fetchone()[0]:
        conn.execute("INSERT INTO public.ledger_settlement_sync_switches (provider, enabled, reason, changed_by, grant_id) "
                     "VALUES (%s, true, 'test: the owner switched it', gen_random_uuid(), gen_random_uuid())", (provider,))


def _synced(rows: list[dict], *, provider="razorpay", status: str | None = "processed", reported: int | None = None,
            receipt=True) -> dict:
    """One settlement as the settlement sync stores it (0099, its own run), and, unless receipt=False, the owner's bank
    receipt of its net."""
    ref, net = rows[0]["settlement_ref"], sum(r["net_minor"] for r in rows)
    with fixture_db() as conn:
        _switch_on(conn, provider)
        run = conn.execute("INSERT INTO public.ledger_settlement_sync_runs (run_id, provider, event, trigger, "
                           "interval_hours, fetch_from) VALUES (gen_random_uuid(), %s, 'started', 'schedule', 1, now()) "
                           "RETURNING run_id", (provider,)).fetchone()[0]
        out = conn.execute("SELECT public.ledger_settlement_sync_apply(%s, %s, %s, %s, %s, %s, %s)",
                           (run, ref, status, rows[0]["utr"], rows[0]["currency"], net if reported is None else reported,
                            Jsonb(rows))).fetchone()[0]
    if receipt and provider == "razorpay" and net > 0:
        _bank_receipt(settlement_ref=ref, amount=net)
    return out


def _bank_receipt(*, settlement_ref: str, amount: int, supersedes: int | None = None) -> int:
    """A Razorpay bank receipt as it is stored, without its passkey (the owner guard is off for this one row; what the
    passkey needs is tested with `importer.receipt`), then the reconciliations and the rematch, as the real call does."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.ledger_settlement_receipts DISABLE TRIGGER ledger_settlement_receipts_owner_guard")
        rid = conn.execute(
            "INSERT INTO public.ledger_settlement_receipts (provider, stage, settlement_ref, reference, currency, "
            "amount_minor, received_on, source, supersedes_id, actor_user_id, grant_id) VALUES ('razorpay', 'bank_credit', "
            "%s, %s, 'INR', %s, current_date, 'owner_passkey', %s, gen_random_uuid(), gen_random_uuid()) RETURNING id",
            (settlement_ref, _ref("BANK"), amount, supersedes)).fetchone()[0]
        conn.execute("ALTER TABLE public.ledger_settlement_receipts ENABLE TRIGGER ledger_settlement_receipts_owner_guard")
        conn.execute("SELECT public.ledger_settlement_reconcile('razorpay', q.ref) FROM (SELECT %s::text AS ref UNION "
                     "SELECT settlement_ref FROM public.ledger_settlement_receipts WHERE id = %s) q",
                     (settlement_ref, supersedes))
        conn.execute("SELECT public.ledger_settlement_rematch(NULL, ARRAY(SELECT s.id FROM public.ledger_settlements s "
                     "JOIN public.ledger_settlement_receipts c ON upper(c.settlement_ref) = upper(s.provider_ref) "
                     "WHERE s.provider = 'razorpay' AND c.id IN (%s, %s)))", (rid, supersedes))
    return rid


def _pay_id(did: str) -> str:
    with fixture_db() as conn:
        return conn.execute("SELECT provider_payment_id FROM public.donations WHERE id = %s", (did,)).fetchone()[0]


def _counts() -> tuple:
    with fixture_db() as conn:
        return tuple(conn.execute(f"SELECT count(*) FROM public.{t}").fetchone()[0] for t in CORE)


def _count(table: str) -> int:
    with fixture_db() as conn:
        return conn.execute(f"SELECT count(*) FROM public.{table}").fetchone()[0]


def _matches(ref: str) -> list[tuple]:
    """(class, diff, expected, settled) of every match row of the line, oldest first."""
    with fixture_db() as conn:
        return conn.execute("SELECT m.class, m.diff_paise, m.expected_inr_paise, m.settled_inr_paise "
                            "FROM public.ledger_settlement_matches m JOIN public.ledger_settlement_lines l "
                            "ON l.id = m.line_id WHERE l.line_ref = %s ORDER BY m.id", (ref,)).fetchall()


def _recon(provider: str, ref: str) -> list[tuple]:
    """(stage, class, provider net, receipt total, diff) of the newest settlement-level reconciliation per stage."""
    with db() as conn:
        return conn.execute("SELECT o_stage, o_class, o_provider_net_minor, o_receipt_total_minor, o_diff_minor "
                            "FROM public.ledger_settlement_reconciliations_list(%s, false) WHERE o_settlement_ref = %s "
                            "AND o_receipt_id IS NULL ORDER BY o_stage", (provider, ref)).fetchall()


def _receipt_rows(ref: str) -> list[tuple]:
    """(class, receipt total) of the receipt-level reconciliation rows that name the reference, newest first."""
    with fixture_db() as conn:
        return conn.execute("SELECT class, receipt_total_minor FROM public.ledger_settlement_reconciliations "
                            "WHERE settlement_ref = %s AND receipt_id IS NOT NULL ORDER BY id DESC", (ref,)).fetchall()


@pytest.fixture
def importer(verifier):  # noqa: F811
    """The recorded owner, enrolled: `importer(rows)` imports and `importer.receipt(...)` records a bank receipt, both
    through the real step-up grant as the app does. `who`: another administrator's; `signed`: what the grant names."""
    uid, sid, auth = enrolled(verifier, "stl-" + secrets.token_hex(4))
    record_owner(uid)

    def present(action, target, params, call, between=None, who=None, during=None):
        u, s, a = who or (uid, sid, auth)
        g = grant(verifier, u, s, a, {"action": action, "target": target, "params": params})
        if between is not None:
            between()  # after the grant was minted, before it is presented
        with db() as conn, conn.transaction(force_rollback=False):
            conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                         (g["grant_id"], u, s, g["action"], g["target"], g["params_hash"]))
            # the grant is spent, the record is not written yet; `during` may return what to do before the commit
            then = during(conn) if during is not None else None
            result = call(conn)
            if then is not None:
                then()
            return result

    def go(rows, *, provider="razorpay", sha=None, name="TEST-ONLY-settlement.csv", unit="minor",
           fmt="razorpay-recon-1", params_rows=None, who=None, between=None, signed_unit=None, during=None):
        sha = sha or secrets.token_hex(32)
        params = {"provider": provider, "rows": str(len(rows) if params_rows is None else params_rows), "sha256": sha,
                  "amount_unit": signed_unit or unit}
        result = present(ACTION, f"settlement-file:{sha}", params, lambda conn: conn.execute(
            "SELECT public.ledger_settlement_import(%s, %s, %s, %s, %s, %s, %s)",
            (provider, name, sha, 1000, fmt, unit, Jsonb(rows))).fetchone()[0], between, who, during)
        return result, sha

    def receipt(*, who=None, signed=None, target=None, during=None, between=None, **kw):
        a = _receipt_values(**kw)
        own, params = _receipt_step_up(a)
        return present(RECEIPT_ACTION, target or own, {**params, **(signed or {})},
                       lambda conn: conn.execute(RECORD, _receipt_args(a)).fetchone()[0], between, who, during)

    go.uid, go.sid, go.auth, go.receipt, go.present = uid, sid, auth, receipt, present
    yield go
    forget_approvers()


def _preview(uid: str, rows, provider="razorpay", sha=None):
    with db() as conn:
        return conn.execute("SELECT public.ledger_settlement_preview(%s, %s, %s, %s)",
                            (uid, provider, sha or secrets.token_hex(32), Jsonb(rows))).fetchone()[0]


def _inr_donation(sid: str, amount: str = "100") -> tuple[str, str]:
    did, pid = _paid_in(sid, amount, amount, "INR")
    assert _post(did) == "recognized"
    return did, pid


# ── grants ─────────────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", ROLES)
def test_grants_matrix(role):
    with fixture_db() as conn:
        for fn in APP_FUNCTIONS | OWNER_FUNCTIONS:
            assert conn.execute("SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, fn)).fetchone()[0] == (
                role == "hyperchat_app" and fn in APP_FUNCTIONS), (role, fn)
        for t in TABLES:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                assert conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{t}", priv)
                                    ).fetchone()[0] == (role == "hyperchat_readonly" and priv == "SELECT"), (role, t)


@pytest.mark.parametrize("role", ["hyperchat_worker", "hyperchat_auth", "hyperchat_readonly", LEDGER])
def test_other_roles_cannot_import_preview_or_record_a_receipt(role):
    with as_role(role) as conn, pytest.raises(REFUSED):
        conn.execute("SELECT public.ledger_settlement_import('razorpay', 'x', %s, 1, 'razorpay-recon-1', 'minor', '[]')",
                     ("a" * 64,))
    with as_role(role) as conn, pytest.raises(REFUSED):
        conn.execute("SELECT public.ledger_settlement_preview(gen_random_uuid(), 'razorpay', %s, '[]')", ("a" * 64,))
    with as_role(role) as conn, pytest.raises(REFUSED):
        conn.execute(RECORD, _receipt_args(_receipt_values(reference="UTRROLE")))


def test_no_role_in_the_cluster_but_the_intended_ones_holds_a_right_the_ledger_poster_included():
    """0094's role list is 0088's RUNTIME and PUBLIC; this sweep is over the catalog, not a list, so a role the list
    missed (or one added later) is caught too: EXECUTE on the nine app definers is hyperchat_app's alone, nobody
    executes the owner-only functions, and readonly's SELECT is the only table right."""
    with fixture_db() as conn:
        roles = [r[0] for r in conn.execute(
            "SELECT rolname::text FROM pg_catalog.pg_roles WHERE rolname LIKE 'hyperchat%%' AND NOT rolsuper "
            "AND rolname <> ALL(%s) ORDER BY 1", (["hyperchat_owner", "hyperchat_migrator"],))]
        assert {"hyperchat_ledger_poster", "hyperchat_ledger", "hyperchat_readonly", "hyperchat_app"} <= set(roles)
        assert set(ROLES) - {"public"} <= set(roles)
        for fn in APP_FUNCTIONS | OWNER_FUNCTIONS:
            executes = {r for r in (*roles, "public") if conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (r, fn)).fetchone()[0]}
            assert executes == ({"hyperchat_app"} if fn in APP_FUNCTIONS else set()), (fn, executes)
        for t in TABLES:
            for priv in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                holders = {r for r in (*roles, "public") if conn.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (r, f"public.{t}", priv)).fetchone()[0]}
                assert holders == ({"hyperchat_readonly"} if priv == "SELECT" else set()), (t, priv, holders)


def test_every_settlement_function_has_the_standard_search_path_and_only_the_nine_are_definers():
    with fixture_db() as conn:
        rows = {r[0]: (r[1], r[2]) for r in conn.execute(
            "SELECT p.oid::regprocedure::text, p.prosecdef, p.proconfig FROM pg_catalog.pg_proc p "
            "WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'ledger\\_settlement\\_%%' "
            "AND p.proname <> 'ledger_settlement_record' "  # 0072's refusing seam is not 0094's
            "AND p.proname !~ '^ledger_settlement_(sync_|discrepancies_list$)'")}  # 0099's: test_settlement_sync_db
    expected = {fn.removeprefix("public.").replace(", ", ","): fn in APP_FUNCTIONS for fn in APP_FUNCTIONS | OWNER_FUNCTIONS}
    assert {k.removeprefix("public.").replace(", ", ","): v[0] for k, v in rows.items()} == expected
    assert all(config == ["search_path=pg_catalog, pg_temp"] for _, config in rows.values()), rows


def test_the_app_cannot_read_or_write_the_tables_only_through_the_definers():
    with db() as conn, pytest.raises(REFUSED):
        conn.execute("SELECT * FROM public.ledger_settlement_lines")
    with db() as conn, pytest.raises(REFUSED):
        conn.execute("SELECT * FROM public.ledger_settlement_receipts")
    with db() as conn, pytest.raises(REFUSED):
        conn.execute("SELECT public.ledger_settlement_status(gen_random_uuid(), now())")


# ── import: matching, idempotency, append-only ──────────────────────────────────────────────────────────────────────

def test_an_exact_inr_payment_is_imported_matched_once_and_idempotent(importer):
    sid = _creator()
    did, pid = _inr_donation(sid)
    ref = _ref("pay_")
    rows = [_line(ref, pid, 10000, fee=200, tax=36)]
    result, sha = importer(rows)
    assert result["result"] == "imported" and result["lines_new"] == 1 and result["classes"] == {"exact": 1}
    assert _matches(ref) == [("exact", 0, 10000, 10000)]
    with fixture_db() as conn:
        f = conn.execute("SELECT source, provider, sha256, size_bytes, mapping, amount_unit, row_count, period_from, "
                         "period_to, imported_by::text FROM public.ledger_settlement_batches").fetchone()
        n = conn.execute("SELECT net_minor FROM public.ledger_settlement_lines WHERE line_ref = %s", (ref,)).fetchone()
        st = conn.execute("SELECT utr FROM public.ledger_settlement_states").fetchall()
        ls = conn.execute("SELECT settled, settled_at IS NOT NULL FROM public.ledger_settlement_line_states").fetchall()
    assert f[:7] == ("file", "razorpay", sha, 1000, "provisional", "minor", 1) and f[7] == f[8]  # the line's own day
    assert f[9] == importer.uid and n == (9764,) and st == [("UTRTEST1",)] and ls == [(True, True)]
    again, _ = importer(rows, sha=sha)  # the same file: answered before any step-up is spent
    assert again == {"result": "already_imported", "batch_id": result["batch_id"]} and _counts() == (1, 1, 1, 1)
    overlap, _ = importer(rows)  # another file with the identical line: idempotent, no second line, no second state
    assert overlap["result"] == "imported" and overlap["lines_new"] == 0 and overlap["lines_existing"] == 1
    assert _counts()[1] == 1 and _count("ledger_settlement_line_states") == 1 and _count("ledger_settlement_states") == 1
    report = _check()
    assert report["ok"] and report["invariants"]["L8"]["ok"], report


def test_a_line_that_disagrees_with_the_stored_one_refuses_the_whole_file(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    ref = _ref("pay_")
    assert importer([_line(ref, pid, 10000)])[0]["result"] == "imported"
    before = _counts()
    other = _line(_ref("pay_"), pid, 5000)
    result, _ = importer([_line(ref, pid, 9999), other])  # same line, a different amount, plus a new one
    assert result == {"result": "conflict", "conflicts": 1} and _counts() == before
    second, _ = importer([_line(ref, pid, 10000, utr="UTROTHER")])  # the same settlement, another UTR
    assert second == {"result": "conflict", "conflicts": 1}


def test_unexplained_and_unmatched_and_not_compared_classes(importer):
    sid = _creator()
    did, pid = _inr_donation(sid)
    pay, refund, fee, ghost = _ref("pay_"), _ref("rfnd_"), _ref("trf_"), _ref("pay_")
    rows = [_line(pay, pid, 9000),  # an INR donation that does not agree: unexplained, never an FX difference
            _line(refund, pid, -2500, kind="refund"),  # linked to its donation, not compared per line
            _line(fee, None, 100, kind="adjustment"),  # no donation at all
            _line(ghost, "pay_TESTghost" + secrets.token_hex(4), 7000)]  # no posted donation yet
    result, _ = importer(rows)
    assert result["classes"] == {"unexplained": 1, "not_compared": 2, "unmatched": 1}
    assert _matches(pay) == [("unexplained", -1000, 10000, 9000)]
    with fixture_db() as conn:
        linked = conn.execute("SELECT m.donation_id::text FROM public.ledger_settlement_matches m "
                              "JOIN public.ledger_settlement_lines l ON l.id = m.line_id WHERE l.line_ref = %s",
                              (refund,)).fetchone()[0]
    assert linked == did and _matches(ghost) == [("unmatched", None, None, None)]


@pytest.mark.parametrize("state", [{"settled": False}, {"settled": None}, {"settled": True, "on_hold": True}])
def test_a_line_the_provider_has_not_settled_is_pending_and_compares_nothing(importer, state):
    sid = _creator()
    did, pid = _inr_donation(sid)
    ref = _ref("pay_")
    line = _line(ref, pid, 9000, **state)  # an amount that would be 'unexplained' if it were compared
    result, _ = importer([line])
    assert result["classes"] == {"pending": 1} and _matches(ref) == [("pending", None, 10000, None)]


def test_a_line_progresses_from_pending_to_settled_without_a_conflict(importer):
    """API data changes as a settlement progresses: the money facts are immutable, the state facts are appended."""
    sid = _creator()
    did, pid = _inr_donation(sid)
    ref = _ref("pay_")
    w = _when()
    importer([_line(ref, pid, 10000, settled=False, when=w)])
    assert _matches(ref) == [("pending", None, 10000, None)]
    later, _ = importer([_line(ref, pid, 10000, settled=True, when=w)])  # the same line, now settled: a state row, not a conflict
    assert later["result"] == "imported" and later["lines_new"] == 0 and later["classes"] == {"exact": 1}
    assert [m[0] for m in _matches(ref)] == ["pending", "exact"] and _count("ledger_settlement_line_states") == 2
    again, _ = importer([_line(ref, pid, 10000, settled=True, when=w)])  # the same state again: nothing new
    assert _count("ledger_settlement_line_states") == 2 and [m[0] for m in _matches(ref)] == ["pending", "exact"]


def test_a_late_posted_donation_is_matched_by_rematch_and_the_newest_row_governs(importer):
    sid = _creator()
    did, pid = _paid_in(sid, "100", "100", "INR")  # paid but not yet posted to the ledger
    ref = _ref("pay_")
    importer([_line(ref, pid, 10000)])
    assert _matches(ref) == [("unmatched", None, None, None)]
    assert _post(did) == "recognized"
    with fixture_db() as conn:
        assert conn.execute("SELECT public.ledger_settlement_rematch(NULL, NULL)").fetchone()[0] == 1
        assert conn.execute("SELECT public.ledger_settlement_rematch(NULL, NULL)").fetchone()[0] == 0  # nothing newer
        status = dict(conn.execute("SELECT * FROM public.ledger_settlement_status(%s, now() + interval '1 minute')",
                                   (sid,)).fetchall())
    assert [m[0] for m in _matches(ref)] == ["unmatched", "exact"]
    assert status["exact"] == 1 and status["donations_without_settlement_line"] == 0


@pytest.mark.parametrize("table", DELETE_ORDER)
@pytest.mark.parametrize("sql", ["UPDATE public.{t} SET id = DEFAULT", "DELETE FROM public.{t}", "TRUNCATE public.{t}"])
def test_the_tables_are_append_only_for_the_owner_too(importer, table, sql):
    sid = _creator()
    _, pid = _inr_donation(sid)
    assert importer([_line(_ref("pay_"), pid, 10000)])[0]["result"] == "imported"
    assert importer.receipt(settlement_ref="setl_TEST1", reference=_ref("BANK"), amount=5)["result"] == "recorded"
    with fixture_db() as conn, pytest.raises((REFUSED, psycopg.errors.FeatureNotSupported)):  # a referenced parent
        conn.execute(sql.format(t=table))  # cannot be truncated at all, whichever check Postgres makes first


# ── Stripe and 0083's provisional FX ─────────────────────────────────────────────────────────────────────────────────

def test_stripe_fx_differences_are_evidence_but_the_donation_stays_unsettled(importer):
    sid = _creator()
    rid = _rate("89.074")
    did = _stripe_paid(sid, "100", "USD", rate_id=rid, rate="89.074")
    assert _spost(did) == "recognized"
    pid = _pay_id(did)
    inr, usd = _ref("txn_"), _ref("txn_")
    status_sql = "SELECT * FROM public.ledger_settlement_status(%s, now() + interval '1 minute')"
    unsettled = "SELECT o_donation_id::text FROM public.ledger_fx_unsettled(%s, now() + interval '1 minute')"
    with fixture_db() as conn:
        assert dict(conn.execute(status_sql, (sid,)).fetchall())["fx_unsettled_without_evidence"] == 1
    # the payout settled in INR at another rate: 100.00 USD recognised as 890740 paise, settled as 889900
    rows = [_line(inr, pid, 889900, settlement="po_TEST1", utr=None, fee=1000, settled=None, status="available")]
    result, _ = importer(rows, provider="stripe", fmt="stripe-itemised-1")
    # the file alone is not evidence for a foreign donation (owner 2026-12-23): nothing is compared
    assert result["classes"] == {"pending": 1} and _matches(inr) == [("pending", None, 890740, None)]
    with fixture_db() as conn:
        assert dict(conn.execute(status_sql, (sid,)).fetchall())["fx_unsettled_without_evidence"] == 1
        assert [r[0] for r in conn.execute(unsettled, (sid,)).fetchall()] == [did]
    assert _synced(rows, provider="stripe", status="paid")["result"] == "applied"  # Stripe itself reports the payout paid
    assert _matches(inr)[1:] == [("fx_difference", -840, 890740, 889900)]
    with fixture_db() as conn:
        status = dict(conn.execute(status_sql, (sid,)).fetchall())
        assert status["fx_difference"] == 1 and status["fx_unsettled_without_evidence"] == 0
        # evidence is not an adjustment: ledger item 6 posts it, so the donation is still unsettled (L-FX-1)
        assert [r[0] for r in conn.execute(unsettled, (sid,)).fetchall()] == [did]
        assert conn.execute("SELECT count(*) FROM public.ledger_entries WHERE entry_kind = 'fx_settlement_adjustment'"
                            ).fetchone()[0] == 0
    # a payout line in USD: the INR value is unknown (G4), so it needs evidence and never counts as settled FX
    rows = [_line(usd, pid, 10000, currency="USD", settlement="po_TEST2", utr=None, settled=None, status="available")]
    result, _ = importer(rows, provider="stripe", fmt="stripe-itemised-1")
    assert result["classes"] == {"pending": 1}
    assert _synced(rows, provider="stripe", status="paid")["result"] == "applied"
    assert _matches(usd)[1:] == [("needs_fx_evidence", None, 890740, None)]
    # a Stripe balance transaction still pending is never compared, whatever its amount
    pending = _ref("txn_")
    rows = [_line(pending, pid, 1, settlement="po_TEST3", utr=None, settled=None, status="pending")]
    result, _ = importer(rows, provider="stripe", fmt="stripe-itemised-1")
    assert result["classes"] == {"pending": 1}
    _synced(rows, provider="stripe", status="paid")  # not even in a payout Stripe calls paid
    assert {m[0] for m in _matches(pending)} == {"pending"}


# ── a file is accepted whole or not at all ──────────────────────────────────────────────────────────────────────────

BAD_ROWS = {
    "unknown_kind": lambda r: {**r, "kind": "bogus"},
    "unknown_column": lambda r: {**r, "email": "donor@example.invalid"},  # never stored: a whole-file refusal
    "net_mismatch": lambda r: {**r, "net_minor": r["net_minor"] + 1},
    "payment_negative": lambda r: {**r, "gross_minor": -5, "net_minor": -5},
    "payment_without_id": lambda r: {**r, "provider_payment_id": None},
    "bad_ref": lambda r: {**r, "line_ref": "has space"},
    "float_amount": lambda r: {**r, "gross_minor": 100.5},
    "bad_time": lambda r: {**r, "occurred_at": "2026-13-45T10:00:00Z"},
    "bad_settled_at": lambda r: {**r, "settled_at": "yesterday"},
    "settled_not_boolean": lambda r: {**r, "settled": "yes"},
    "bad_status": lambda r: {**r, "provider_status": "Available!"},
    "half_customer_facing": lambda r: {**r, "customer_facing_minor": 100},
    "bad_currency": lambda r: {**r, "currency": "inr"},
}


@pytest.mark.parametrize("case", sorted(BAD_ROWS))
def test_one_bad_row_refuses_the_whole_file_and_writes_nothing(importer, case):
    sid = _creator()
    _, pid = _inr_donation(sid)
    good = _line(_ref("pay_"), pid, 10000)
    bad = BAD_ROWS[case](_line(_ref("pay_"), pid, 4000))
    result, _ = importer([good, bad])
    assert result == {"result": "bad_row", "detail": "2"} and _counts() == (0, 0, 0, 0)


def test_duplicate_lines_and_two_utrs_for_one_settlement_are_refused(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    line = _line(_ref("pay_"), pid, 10000)
    assert importer([line, line])[0]["result"] == "duplicate_line"
    assert importer([_line(_ref("pay_"), pid, 100, utr="UTRA"), _line(_ref("pay_"), pid, 100, utr="UTRB")]
                    )[0]["result"] == "utr_conflict"
    assert _counts() == (0, 0, 0, 0)


@pytest.mark.parametrize("rows", [[], "not-an-array", None])
def test_a_missing_or_malformed_row_list_is_refused(importer, rows):
    with db() as conn:
        result = conn.execute("SELECT public.ledger_settlement_import('razorpay', 'x.csv', %s, 10, 'razorpay-recon-1', "
                              "'minor', %s)", (secrets.token_hex(32), Jsonb(rows) if rows is not None else None)
                              ).fetchone()[0]
    assert result == {"result": "bad_request"}


# ── step-up and the actor ───────────────────────────────────────────────────────────────────────────────────────────

def test_a_grant_is_required_even_in_draft_and_must_match_the_file(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    rows = [_line(_ref("pay_"), pid, 10000)]
    with db() as conn:  # no grant at all, draft enforcement: still refused, nothing written
        assert conn.execute("SELECT public.ledger_settlement_import('razorpay', 'x.csv', %s, 10, 'razorpay-recon-1', "
                            "'minor', %s)", (secrets.token_hex(32), Jsonb(rows))).fetchone()[0] == {
            "result": "step_up_required"}
    with pytest.raises(psycopg.Error):  # a grant for another row count is not this file's grant
        importer(rows, params_rows=7)
    assert _counts() == (0, 0, 0, 0)


@pytest.mark.parametrize("change", ["is_active = false", "role = 'streamer'"])
def test_an_inactive_or_demoted_admin_cannot_import_even_with_a_grant(importer, change):
    """The grant is minted for an active admin, then the account changes before it is presented: nothing is written.
    The recorded owner must be an active administrator at that moment, and nobody takes their place."""
    sid = _creator()
    _, pid = _inr_donation(sid)

    def alter():
        with fixture_db() as conn:
            conn.execute(f"UPDATE public.users SET {change} WHERE id = %s", (importer.uid,))
    try:
        result, _ = importer([_line(_ref("pay_"), pid, 10000)], between=alter)
    finally:
        with fixture_db() as conn:
            conn.execute("UPDATE public.users SET is_active = true, role = 'admin' WHERE id = %s", (importer.uid,))
    assert result == {"result": "owner_inactive"} and _counts() == (0, 0, 0, 0)


def test_only_the_recorded_owner_imports_or_records_a_receipt_whoever_else_has_a_passkey(importer, verifier):  # noqa: F811
    sid = _creator()
    _, pid = _inr_donation(sid)
    other = enrolled(verifier, "stl-other-" + secrets.token_hex(4))
    rows = [_line(_ref("pay_"), pid, 10000)]
    assert importer(rows, who=other)[0] == {"result": "not_owner"}
    assert importer.receipt(reference="UTRNOT", amount=5, who=other) == {"result": "not_owner"}
    forget_approvers()  # as V2 ships: no owner is recorded, and no administrator stands in
    assert importer(rows)[0] == {"result": "owner_unset"}
    assert importer.receipt(reference="UTRNOT", amount=5) == {"result": "owner_unset"}
    assert _counts() == (0, 0, 0, 0) and _count("ledger_settlement_receipts") == 0


# ── the owner's session, between the passkey and the record (common session check) ───────────────────────────────────

REVOKE = "UPDATE public.sessions SET revoked_at = now() WHERE id = %s"


def _file(importer, during=None, between=None) -> str:
    _, pid = _inr_donation(_creator())
    return importer([_line(_ref("pay_"), pid, 10000)], during=during, between=between)[0]["result"]


def _bank(importer, during=None, between=None) -> str:
    return importer.receipt(reference="UTRSESS", amount=5, during=during, between=between)["result"]


@pytest.fixture(params=[(_file, "imported"), (_bank, "recorded")], ids=["import", "receipt"])
def evidence(request, importer):
    """(record it, the answer when it worked). The owner has a second live session throughout: it is no substitute."""
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.sessions (user_id, token_hash, csrf_token_hash, idle_expires_at, "
                     "absolute_expires_at) VALUES (%s, %s, %s, now() + interval '1 hour', now() + interval '1 hour')",
                     (importer.uid, secrets.token_hex(32), secrets.token_hex(32)))
    return (lambda during=None, between=None: request.param[0](importer, during, between)), request.param[1]


def _nothing_recorded() -> bool:
    return _counts() == (0, 0, 0, 0) and _count("ledger_settlement_receipts") == 0


def _wait_until_awaited(pid: int) -> None:
    deadline = time.monotonic() + 10
    with fixture_db() as conn:
        while time.monotonic() < deadline:
            if conn.execute("SELECT 1 FROM pg_stat_activity WHERE %s = ANY (pg_blocking_pids(pid))", (pid,)).fetchone():
                return
            time.sleep(0.02)
    raise AssertionError("nobody waited for the first transaction")


@pytest.mark.parametrize("column", ["idle_expires_at", "absolute_expires_at"])
def test_a_session_that_expires_during_the_transaction_records_nothing(importer, evidence, column):
    record, _ = evidence

    def soon():  # after the passkey was given, before it is spent
        with fixture_db() as conn:
            conn.execute(f"UPDATE public.sessions SET {column} = clock_timestamp() + interval '2 seconds' WHERE id = %s",
                         (importer.sid,))

    def expires(conn):
        opened = conn.execute("SELECT now()").fetchone()[0]
        time.sleep(2.2)
        with fixture_db() as other:  # over by the clock, still ahead of this transaction's now()
            assert other.execute(f"SELECT {column} < clock_timestamp() AND {column} > %s FROM public.sessions WHERE id = %s",
                                 (opened, importer.sid)).fetchone()[0]
    assert record(expires, soon) == "not_authorized" and _nothing_recorded()


@pytest.mark.parametrize("kept", [True, False], ids=["committed", "rolled back"])
def test_a_sign_out_that_came_first_decides(importer, evidence, kept):
    """It is open when the passkey is to be spent: that waits, and then reads the outcome."""
    record, worked = evidence
    waited = []
    with fixture_db() as first:
        def finish():
            try:
                _wait_until_awaited(first.info.backend_pid)
                waited.append(True)
            finally:
                first.execute("COMMIT" if kept else "ROLLBACK")  # in any case: the test fails then and does not hang
        thread = threading.Thread(target=finish, daemon=True)

        def sign_out():
            first.execute("BEGIN")
            assert first.execute(REVOKE, (importer.sid,)).rowcount == 1
            thread.start()
        result = record(between=sign_out)
        thread.join(20)
    assert waited == [True]
    if kept:
        assert result == "step_up_required" and _nothing_recorded()  # the passkey was never spent
    else:
        assert result == worked


def test_no_sign_out_comes_between_the_spent_passkey_and_the_record(importer, evidence):
    record, worked = evidence

    def sign_out(_):
        with fixture_db() as other:
            other.execute("SET lock_timeout = '300ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):  # the spent passkey holds the session
                other.execute(REVOKE, (importer.sid,))
    assert record(sign_out) == worked


def test_a_sign_out_that_comes_second_waits_for_the_record(importer, evidence):
    record, worked = evidence
    waited = []

    def sign_out_later(_):
        def try_it():
            with fixture_db() as other:
                other.execute("SET lock_timeout = '300ms'")
                with pytest.raises(psycopg.errors.LockNotAvailable):
                    other.execute(REVOKE, (importer.sid,))
                waited.append(True)
        return try_it
    assert record(sign_out_later) == worked and waited == [True]
    with fixture_db() as other:
        assert other.execute(REVOKE, (importer.sid,)).rowcount == 1


@pytest.mark.parametrize("change", ["is_active = false", "role = 'streamer'"])
def test_the_account_cannot_change_between_the_spent_passkey_and_the_record(importer, evidence, change):
    record, worked = evidence

    def demote(_):
        with fixture_db() as other:
            other.execute("SET lock_timeout = '300ms'")
            with pytest.raises(psycopg.errors.LockNotAvailable):
                other.execute(f"UPDATE public.users SET {change} WHERE id = %s", (importer.uid,))
    assert record(demote) == worked


@pytest.mark.parametrize("level", [psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE])
def test_the_owners_check_refuses_a_stricter_isolation_level(importer, level):
    rows = [_line(_ref("pay_"), _inr_donation(_creator())[1], 10000)]
    with db() as conn:
        conn.isolation_level = level
        for sql, args in ((RECORD, _receipt_args(_receipt_values(reference="UTRISO", amount=5))),
                          ("SELECT public.ledger_settlement_import('razorpay', 'x.csv', %s, 10, 'razorpay-recon-1', 'minor', "
                           "%s)", (secrets.token_hex(32), Jsonb(rows))),
                          ("SELECT public.ledger_settlement_transfer_preview(%s, '{}')", (importer.uid,))):
            with pytest.raises(psycopg.errors.InvalidTransactionState, match="READ COMMITTED"), conn.transaction():
                conn.execute(sql, args)
    assert _nothing_recorded()


def test_the_passkey_names_the_amount_unit_of_the_file(importer):
    """The same bytes read as rupees or as paise differ a hundredfold, and the SHA-256 is the same."""
    sid = _creator()
    _, pid = _inr_donation(sid)
    with pytest.raises(REFUSED):
        importer([_line(_ref("pay_"), pid, 10000)], unit="major", signed_unit="minor")
    assert _counts() == (0, 0, 0, 0)


def _sync(row: dict, *more: dict) -> str:
    """The provider's API reports these lines of one settlement now (0099's functions, as the sync's own role)."""
    rows = [row, *more]
    with db("hyperchat_settle") as conn:
        with fixture_db() as owner, owner.transaction():  # the next pass is due at once
            owner.execute("ALTER TABLE public.ledger_settlement_sync_runs DISABLE TRIGGER USER")
            owner.execute("DELETE FROM public.ledger_settlement_sync_runs")
            owner.execute("ALTER TABLE public.ledger_settlement_sync_runs ENABLE TRIGGER USER")
            _switch_on(owner, "razorpay")
        started = conn.execute("SELECT public.ledger_settlement_sync_start('razorpay', 1, 7, 3)").fetchone()[0]
        assert "run_id" in started, started
        return conn.execute("SELECT public.ledger_settlement_sync_apply(%s, %s, 'processed', %s, 'INR', %s, %s)",
                            (started["run_id"], row["settlement_ref"], row["utr"], sum(r["net_minor"] for r in rows), Jsonb(rows))
                            ).fetchone()[0]["result"]


def _state(line: str) -> tuple | None:
    """The line's newest state: (settled, on hold, the source that reported it)."""
    with fixture_db() as conn:
        return conn.execute("SELECT t.settled, t.on_hold, b.source FROM public.ledger_settlement_line_states t "
                            "JOIN public.ledger_settlement_lines l ON l.id = t.line_id "
                            "JOIN public.ledger_settlement_batches b ON b.id = t.batch_id "
                            "WHERE l.line_ref = %s ORDER BY t.id DESC LIMIT 1", (line,)).fetchone()


API_READ = "('api:' || s.provider_ref) IN (SELECT b.label FROM public.ledger_settlement_batches b"
API_READ_END = "WHERE b.source = p_provider || '_api')"


@contextmanager
def _asking_instead(condition: str | None):
    """A control: the import and the preview with another question than "has the API read this settlement?"."""
    shipped = []
    with fixture_db() as conn:
        for signature in ("public.ledger_settlement_import(text, text, text, bigint, text, text, jsonb)",
                          "public.ledger_settlement_preview(uuid, text, text, jsonb)"):
            text = conn.execute("SELECT pg_get_functiondef(%s::regprocedure)", (signature,)).fetchone()[0]
            assert text.count(API_READ) == 1
            start = text.index(API_READ)
            end = text.index(API_READ_END, start) + len(API_READ_END)
            shipped.append(text)
            if condition is not None:
                conn.execute(text[:start] + condition + text[end:])
    try:
        yield
    finally:
        with fixture_db() as conn:
            for text in shipped:
                conn.execute(text)


A_STATE_OF_THE_API = ("EXISTS (SELECT 1 FROM public.ledger_settlement_line_states a JOIN public.ledger_settlement_batches b "
                      "ON b.id = a.batch_id WHERE a.line_id = l.id AND b.source <> 'file')")


@pytest.mark.parametrize("condition", [None, A_STATE_OF_THE_API], ids=["shipped", "control"])
@pytest.mark.parametrize("read", ["same", "same, nothing new", "no values", "no values, after a file"])
def test_what_the_api_has_read_no_file_changes_whatever_the_read_stored(importer, read, condition):
    """The sync stores a line's state only when it is new. The control asks for a stored state of the API."""
    _, pid = _inr_donation(_creator())
    ref = _ref("pay_")
    held = _line(ref, pid, 10000, on_hold=True)
    others = [_line(_ref("adj_"), None, 100, kind="adjustment")] if read == "same, nothing new" else []
    if others:
        assert _sync(*others) == "applied"  # the settlement is known; the file adds the line
    if read != "no values":
        assert importer([held])[0]["result"] == "imported"
    said = {**held, "settled": None, "on_hold": None, "settled_at": None} if read.startswith("no values") else held
    assert _sync(said, *others) == ("already_applied" if others else "applied")
    state = _state(ref)
    assert state == (None if read == "no values" else (True, True, "file"))  # the read itself stored no state
    rows = _count("ledger_settlement_line_states"), _count("ledger_settlement_batches")
    assert _sync(said, *others) == "already_applied"
    assert (_count("ledger_settlement_line_states"), _count("ledger_settlement_batches")) == rows
    released = {**held, "on_hold": False}
    with _asking_instead(condition):
        previewed = _preview(importer.uid, [released])["classes"]
        assert previewed == importer([released])[0]["classes"] == {"exact" if condition else "pending": 1}
    if condition:
        assert _state(ref) == (True, False, "file")
        return
    assert _state(ref) == state
    assert _sync(released, *others) == "applied"  # the provider still corrects everything
    assert _state(ref) == (True, False, "razorpay_api") and _matches(ref)[-1][0] == "exact"


@pytest.mark.parametrize("protected", [False, True])
def test_a_file_never_lifts_a_hold_the_providers_api_reported(importer, protected):
    """`protected=False` is the control: the same import without 0124's condition."""
    _, pid = _inr_donation(_creator())
    ref = _ref("pay_")
    held = _line(ref, pid, 10000, on_hold=True)
    assert _sync(held) == "applied" and _state(ref) == (True, True, "razorpay_api")
    with _asking_instead(None if protected else "false"):
        assert importer([{**held, "on_hold": False}])[0]["result"] == "imported"  # exported before the hold was set
    if not protected:
        assert _state(ref) == (True, False, "file")
        return
    assert _state(ref) == (True, True, "razorpay_api") and _matches(ref)[-1][0] == "pending"
    assert _sync({**held, "on_hold": False}) == "applied"  # only the provider lifts it
    assert _state(ref) == (True, False, "razorpay_api")


@pytest.mark.parametrize("held, expected", [(True, "pending"), (False, "exact"), (None, "exact")])  # None: 0122
def test_the_preview_classes_a_line_the_api_reported_as_the_import_will(importer, held, expected):
    """The file says the opposite of the provider's API; both answers follow the API."""
    _, pid = _inr_donation(_creator())
    line = _line(_ref("pay_"), pid, 10000, on_hold=held)
    assert _sync(line) == "applied"
    row = {**line, "on_hold": not held}
    preview = _preview(importer.uid, [row])["classes"]
    assert preview == importer([row])[0]["classes"] == {expected: 1}


def test_the_preview_still_needs_a_signed_in_administrator(importer):
    """0122's check is still in the text 0124 writes; the recorded owner is signed in throughout."""
    rows = [_line(_ref("pay_"), None, 100, kind="adjustment")]
    who = acting_admin()
    assert _preview(who.user.id, rows)["result"] == "preview"
    with fixture_db() as conn:
        conn.execute("UPDATE public.sessions SET revoked_at = now() WHERE id = %s", (who.session.id,))
    assert _preview(who.user.id, rows) == {"result": "not_authorized"}


def test_a_file_still_updates_a_line_only_files_have_reported(importer):
    _, pid = _inr_donation(_creator())
    ref = _ref("pay_")
    held = _line(ref, pid, 10000, on_hold=True)
    assert importer([held])[0]["result"] == importer([{**held, "on_hold": False}])[0]["result"] == "imported"
    assert _state(ref) == (True, False, "file")


# ── dry run, batch list ────────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("case", CASES)
def test_the_session_of_the_approval_is_checked_again_right_before_the_import(importer, verifier, case):  # noqa: F811
    _, pid = _inr_donation(_creator())
    rows, sha = [_line(_ref("pay_"), pid, 10000)], secrets.token_hex(32)
    g = grant(verifier, importer.uid, importer.sid, importer.auth, {
        "action": ACTION, "target": f"settlement-file:{sha}", "params": {"provider": "razorpay", "rows": "1", "sha256": sha,
                                                               "amount_unit": "minor"}})
    CASES[case](Op(g["grant_id"], lambda conn: conn.execute(
        "SELECT public.ledger_settlement_import('razorpay', 'TEST-ONLY.csv', %s, 1000, 'razorpay-recon-1', 'minor', %s)",
        (sha, Jsonb(rows))).fetchone()[0]["result"], lambda: sum(_count(t) for t in DELETE_ORDER), "imported",
        "already_imported", disabled="owner_inactive", lock="pg_advisory_xact_lock(1936025708, 0)"))


def test_the_preview_classifies_but_writes_nothing_not_even_a_batch_row(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    rows = [_line(_ref("pay_"), pid, 10000), _line(_ref("pay_"), pid, 7000), _line(_ref("pay_"), pid, 1, settled=False)]
    result = _preview(importer.uid, rows)
    assert result["result"] == "preview" and result["writes"] is False
    assert (result["lines_new"], result["lines_existing"], result["conflicts"]) == (3, 0, 0)
    assert result["classes"] == {"exact": 1, "unexplained": 1, "pending": 1}
    assert _counts() == (0, 0, 0, 0) and all(_count(t) == 0 for t in DELETE_ORDER)
    assert _preview(importer.uid, rows + [{"kind": "bogus"}])["result"] == "bad_row"
    with db() as conn:
        assert conn.execute("SELECT public.ledger_settlement_preview(gen_random_uuid(), 'razorpay', %s, %s)",
                            ("a" * 64, Jsonb(rows))).fetchone()[0] == {"result": "not_authorized"}
    imported, sha = importer(rows)
    assert _preview(importer.uid, rows, sha=sha) == {"result": "already_imported"}
    changed = [{**rows[0], "gross_minor": 1, "net_minor": 1}]
    assert _preview(importer.uid, changed)["conflicts"] == 1


def test_the_batch_list_gives_the_stored_hashes_newest_first(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    first, sha1 = importer([_line(_ref("pay_"), pid, 10000)], name="TEST-ONLY-a.csv")
    second, sha2 = importer([_line(_ref("pay_"), pid, 4000)], name="TEST-ONLY-b.csv")
    with db() as conn:
        listed = conn.execute("SELECT o_sha256, o_label, o_mapping, o_source FROM public.ledger_settlement_batches_list()"
                              ).fetchall()
    assert listed == [(sha2, "TEST-ONLY-b.csv", "provisional", "file"), (sha1, "TEST-ONLY-a.csv", "provisional", "file")]


# ── the bank receipt: a separate record, reconciled against the provider's net ──────────────────────────────────────

def test_a_receipt_is_a_separate_record_reconciled_against_the_provider_net(importer):
    sid = _creator()
    _, pid1 = _inr_donation(sid, "100")
    _, pid2 = _inr_donation(sid, "50")
    settlement = _ref("setl_")
    importer([_line(_ref("pay_"), pid1, 10000, fee=200, tax=36, settlement=settlement),
              _line(_ref("pay_"), pid2, 5000, fee=100, tax=18, settlement=settlement)])  # net 9764 + 4882 = 14646
    assert _recon("razorpay", settlement) == [("bank_credit", "no_receipt", 14646, None, None)]
    short = importer.receipt(settlement_ref=settlement, reference="UTRBANK1", amount=14000, last4="4321",
                             note="from the statement")
    assert short["result"] == "recorded"
    assert _recon("razorpay", settlement) == [("bank_credit", "short", 14646, 14000, -646)]
    fixed = importer.receipt(settlement_ref=settlement, reference="UTRBANK1", amount=14646,
                             supersedes=short["receipt_id"])
    assert fixed["result"] == "recorded"  # a correction keeps the bank reference and replaces the earlier row
    assert _recon("razorpay", settlement) == [("bank_credit", "matched", 14646, 14646, 0)]
    over = importer.receipt(settlement_ref=settlement, reference="UTRBANK2", amount=100)
    assert _recon("razorpay", settlement) == [("bank_credit", "over", 14646, 14746, 100)]
    gone = importer.receipt(settlement_ref=settlement, reference="UTRBANK2", amount=0, supersedes=over["receipt_id"])
    assert gone["result"] == "recorded" and _recon("razorpay", settlement)[0][1] == "matched"  # withdrawn
    with db() as conn:
        listed = conn.execute("SELECT o_id, o_current, o_amount_minor, o_supersedes_id FROM "
                              "public.ledger_settlement_receipts_list() ORDER BY o_id").fetchall()
        open_rows = conn.execute("SELECT o_class FROM public.ledger_settlement_reconciliations_list('razorpay', true)"
                                 ).fetchall()
    assert [(r[0], r[1]) for r in listed] == [(short["receipt_id"], False), (fixed["receipt_id"], True),
                                              (over["receipt_id"], False), (gone["receipt_id"], False)]
    assert open_rows == []  # matched is not open
    with fixture_db() as conn:  # the provider's own data was never touched by a receipt
        assert conn.execute("SELECT count(*) FROM public.ledger_settlement_lines WHERE settlement_id IN "
                            "(SELECT id FROM public.ledger_settlements WHERE provider_ref = %s)", (settlement,)
                            ).fetchone()[0] == 2


def _document(**kw) -> dict:
    return {"kind": "bank_receipt", "sha256": secrets.token_hex(32), "name": "TEST-ONLY-receipt.pdf", **kw}


def _receipt_values(**kw) -> dict:
    return {"provider": "razorpay", "stage": "bank_credit", "settlement_ref": "setl_TEST1", "reference": None,
            "currency": "INR", "amount": 1, "received_on": date.today(), "last4": None, "note": None,
            "supersedes": None, "documents": [] if kw.get("amount") == 0 else [_document()], **kw}


def _receipt_args(a: dict) -> tuple:
    return (*(a[k] for k in ("provider", "stage", "settlement_ref", "reference", "currency", "amount", "received_on",
                             "last4", "note", "supersedes")), Jsonb(a["documents"]))


def _receipt_step_up(a: dict) -> tuple[str, dict]:
    """(target, params) the owner's passkey names for these values."""
    docs = documents_sha256([ReceiptDocument(**d) for d in a["documents"]])
    return (f"settlement-receipt-withdraw:{a['supersedes']}" if a["amount"] == 0 else f"settlement-receipt:{docs}",
            {"provider": a["provider"], "stage": a["stage"], "settlement_ref": a["settlement_ref"],
             "reference": a["reference"], "currency": a["currency"], "amount_minor": a["amount"],
             "received_on": a["received_on"].isoformat(), "bank_last4": a["last4"], "note": a["note"],
             "supersedes": a["supersedes"], "documents_sha256": docs})


def _receipt_call(**kw) -> dict:
    """The app's call without any grant: every refusal but the last comes before the passkey."""
    with db() as conn, conn.transaction():
        return conn.execute(RECORD, _receipt_args(_receipt_values(**kw))).fetchone()[0]


def _receipt_refusal(**kw) -> str:
    return _receipt_call(**{"reference": "UTRX1", "amount": 100, **kw})["result"]


def test_a_receipt_is_refused_when_it_is_malformed_duplicated_or_for_another_provider_stage(importer):
    base = {"settlement_ref": "setl_TEST1", "reference": "UTRDUP1", "amount": 100}
    assert importer.receipt(**base)["result"] == "recorded"
    assert _receipt_refusal(**base) == "duplicate_reference"  # one bank reference, one receipt
    assert _receipt_refusal(**{**base, "reference": "utrDup1"}) == "duplicate_reference"  # 0122: whatever its case
    for bad, want in (({"stage": "partner_received"}, "bad_request"),  # Razorpay has no US partner stage
                      ({"provider": "stripe"}, "bad_request"),  # Stripe has no bank_credit stage
                      ({"currency": "inr"}, "bad_request"), ({"amount": -1}, "bad_request"),
                      ({"amount": 0}, "bad_request"), ({"received_on": date.today() + timedelta(days=5)}, "bad_request"),
                      ({"received_on": date(2019, 12, 31)}, "bad_request"), ({"reference": "bad ref"}, "bad_request"),
                      ({"last4": "12"}, "bad_request"), ({"note": "x" * 501}, "bad_request"),
                      ({"reference": None}, "bad_request"),  # a missing value is refused, never assumed
                      ({"note": "two\nlines"}, "bad_request"), ({"documents": []}, "bad_request"),
                      ({"documents": [_document(kind="invoice")]}, "bad_request"),
                      ({"documents": [_document(sha256="A" * 64)]}, "bad_request"),
                      ({"documents": [_document(name="a/b.pdf")]}, "bad_request"),
                      ({"documents": [_document(name="a\nb.pdf")]}, "bad_request"),
                      ({"documents": [_document(sha256="a" * 64), _document(sha256="a" * 64)]}, "bad_request"),
                      ({"documents": [_document(url="x")]}, "bad_request"), ({"documents": ["x"]}, "bad_request"),
                      ({"documents": [{"kind": "fira", "sha256": "a" * 64}]}, "bad_request"),
                      ({"documents": {}}, "bad_request"), ({"documents": [_document() for _ in range(21)]}, "bad_request"),
                      ({"settlement_ref": "has space"}, "bad_request"), ({"supersedes": 99999999}, "not_found")):
        assert _receipt_refusal(**{**base, "reference": "UTRX" + secrets.token_hex(3), **bad}) == want, bad
    first = importer.receipt(settlement_ref=None, reference="UTRFIRST", amount=5, provider="stripe",
                             stage="partner_received", currency="USD")
    assert _receipt_refusal(settlement_ref=None, reference="UTRSECOND", amount=5,
                            supersedes=first["receipt_id"]) == "bad_request"  # superseding across provider or stage
    ok = importer.receipt(settlement_ref=None, reference="UTRFIRST", amount=6, provider="stripe",
                          stage="partner_received", currency="USD", supersedes=first["receipt_id"])
    assert ok["result"] == "recorded"
    assert _receipt_refusal(provider="stripe", stage="partner_received", settlement_ref=None, reference="UTRTHIRD",
                            currency="USD", amount=7, supersedes=first["receipt_id"]) == "already_superseded"


@pytest.mark.parametrize("changed", [{"amount_minor": 99}, {"currency": "USD"}, {"reference": "UTROTHER"},
                                     {"settlement_ref": "setl_OTHER"}, {"received_on": "2026-01-01"}, {"note": "other"},
                                     {"bank_last4": "0000"}, {"supersedes": 5}, {"documents_sha256": "b" * 64}])
def test_a_receipt_needs_a_grant_even_in_draft_for_exactly_the_values_it_stores(importer, changed):
    base = {"settlement_ref": "setl_TEST1", "reference": "UTRBOUND", "amount": 100, "last4": "4321", "note": "as signed"}
    assert _receipt_call(**base) == {"result": "step_up_required"}
    with pytest.raises(REFUSED):
        importer.receipt(**base, signed=changed)
    with pytest.raises(REFUSED):  # another receipt's documents
        importer.receipt(**base, target="settlement-receipt:" + "b" * 64)
    assert _count("ledger_settlement_receipts") == 0 and _count("ledger_settlement_documents") == 0


def test_the_documents_are_stored_by_hash_and_name_and_the_passkey_names_them_in_any_order(importer):
    docs = [_document(kind="fira", name="Überweisung | März.pdf"), _document(name="z.pdf"), _document(name="a.pdf")]
    lines = sorted(f"{d['kind']}|{d['sha256']}|{d['name']}" for d in docs)
    assert documents_sha256([ReceiptDocument(**d) for d in docs[::-1]]) == hashlib.sha256(
        "\n".join(["documents-1", *lines]).encode()).hexdigest()
    got = importer.receipt(reference="UTRDOCS", amount=5, documents=docs)
    assert got["result"] == "recorded"
    with db() as conn:
        listed = conn.execute("SELECT o_source, o_documents FROM public.ledger_settlement_receipts_list()").fetchall()
    assert listed == [("owner_passkey", docs)]
    with fixture_db() as conn:
        assert conn.execute("SELECT r.actor_user_id::text, g.user_id::text, g.claimed_at IS NOT NULL "
                            "FROM public.ledger_settlement_receipts r JOIN public.stepup_grants g ON g.id = r.grant_id"
                            ).fetchall() == [(importer.uid, importer.uid, True)]
        for sql in ("UPDATE public.ledger_settlement_documents SET name = 'x'",
                    "DELETE FROM public.ledger_settlement_documents", "TRUNCATE public.ledger_settlement_documents CASCADE"):
            with pytest.raises(psycopg.Error, match="append-only"):
                conn.execute(sql)


def test_a_bank_reference_is_unique_whatever_its_case_until_its_receipt_is_withdrawn(importer):
    first = importer.receipt(reference="UtrCase1", amount=5)
    assert _receipt_refusal(reference="UTRCASE1", settlement_ref=None) == "duplicate_reference"
    usd = {"provider": "stripe", "stage": "partner_received", "currency": "USD", "settlement_ref": None}
    assert importer.receipt(**usd, reference="UTRCASE1", amount=5)["result"] == "recorded"  # another bank's own list
    assert _receipt_refusal(**usd, reference="utrcase1") == "duplicate_reference"
    assert importer.receipt(amount=0, supersedes=first["receipt_id"])["result"] == "recorded"
    assert importer.receipt(reference="UTRCASE1", amount=5)["result"] == "recorded"
    assert _count("ledger_settlement_receipts") == 4  # nothing was changed or deleted


@pytest.mark.parametrize("grants", [1, 2])
def test_two_receipts_in_one_transaction_need_a_grant_each(importer, verifier, grants):  # noqa: F811
    first, second = (_receipt_values(reference=_ref("UTRTWO"), amount=n) for n in (5, 6))
    target, params = _receipt_step_up(second)
    own = grant(verifier, importer.uid, importer.sid, importer.auth,
                {"action": RECEIPT_ACTION, "target": target, "params": params}) if grants == 2 else None

    def both(conn):
        if own:
            conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)", (
                own["grant_id"], importer.uid, importer.sid, own["action"], own["target"], own["params_hash"]))
        return [conn.execute(RECORD, _receipt_args(a)).fetchone()[0]["result"] for a in (first, second)]

    def go():
        return importer.present(RECEIPT_ACTION, *_receipt_step_up(first), both)
    if grants == 1:
        with pytest.raises(REFUSED, match="needs its own|step-up required"):
            go()
        assert _nothing_recorded()
        return
    assert go() == ["recorded", "recorded"]
    with fixture_db() as conn:  # each names the grant of its own values
        assert conn.execute("SELECT r.reference, g.target FROM public.ledger_settlement_receipts r "
                            "JOIN public.stepup_grants g ON g.id = r.grant_id ORDER BY r.id").fetchall() == [
            (a["reference"], _receipt_step_up(a)[0]) for a in (first, second)]


def test_two_receipts_of_one_bank_reference_at_the_same_moment_wait_for_each_other(importer):
    second: list[str] = []
    other = threading.Thread(target=lambda: second.append(_receipt_refusal(reference="utrSAME1")), daemon=True)

    def meanwhile(conn):
        def before_the_commit():
            other.start()
            other.join(1)
            assert other.is_alive()  # it waits for this transaction; without the lock it would ask for a passkey
        return before_the_commit
    assert importer.receipt(reference="UTRSAME1", amount=5, during=meanwhile)["result"] == "recorded"
    other.join(30)
    assert second == ["duplicate_reference"] and _count("ledger_settlement_receipts") == 1


def test_a_correction_to_another_settlement_takes_the_receipt_from_the_old_one(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    wrong, right = _ref("setl_"), _ref("setl_")
    for settlement in (wrong, right):
        importer([_line(_ref("pay_"), pid, 10000, settlement=settlement)])
    first = importer.receipt(settlement_ref=wrong, reference="UTRMOVE", amount=10000)
    assert _recon("razorpay", wrong)[0][1] == "matched"
    importer.receipt(settlement_ref=right, reference="UTRMOVE", amount=10000, supersedes=first["receipt_id"])
    assert _recon("razorpay", wrong)[0][1] == "no_receipt" and _recon("razorpay", right)[0][1] == "matched"


def test_the_database_refuses_evidence_without_the_owners_passkey_the_schema_owner_too(importer):
    got = importer.receipt(reference="UTRGUARD", amount=5)
    batch = ("INSERT INTO public.ledger_settlement_batches (provider, label, sha256, size_bytes, format_version, "
             "amount_unit, row_count, imported_by, grant_id) SELECT 'razorpay', 'x.csv', repeat('c', 64), 1, "
             "'razorpay-recon-1', 'minor', 1, r.actor_user_id, r.grant_id FROM public.ledger_settlement_receipts r")
    receipt = ("INSERT INTO public.ledger_settlement_receipts (provider, stage, reference, currency, amount_minor, "
               "received_on, source, actor_user_id, grant_id) SELECT 'razorpay', 'bank_credit', 'UTRRAW', 'INR', 5, "
               "current_date, {}, {}, {} FROM public.ledger_settlement_receipts r")
    document = ("INSERT INTO public.ledger_settlement_documents (receipt_id, kind, sha256, name) "
                f"VALUES ({int(got['receipt_id'])}, 'fira', repeat('c', 64), 'late.pdf')")
    with fixture_db() as conn:
        for sql in (batch, document, receipt.format("'owner_entry'", "NULL", "NULL"),
                    receipt.format("'owner_passkey'", "r.actor_user_id", "r.grant_id"),  # a grant of an earlier change
                    receipt.format("'owner_passkey'", "r.actor_user_id", "gen_random_uuid()")):
            with pytest.raises(REFUSED, match="passkey of the recorded owner"):
                conn.execute(sql)
    assert _count("ledger_settlement_receipts") == 1 and _count("ledger_settlement_documents") == 1


def test_no_hyperchat_control_receipt_for_stripe_exists():
    # no approved arrangement (Q-113): a Stripe hyperchat_control receipt is refused
    assert _receipt_call(provider="stripe", stage="hyperchat_control", settlement_ref=None, reference="UTRCTRL",
                         currency="USD", amount=5)["result"] == "arrangement_not_approved"
    with fixture_db() as conn, pytest.raises(psycopg.errors.CheckViolation), conn.transaction():
        # the table's own CHECK, the guard aside
        conn.execute("ALTER TABLE public.ledger_settlement_receipts DISABLE TRIGGER ledger_settlement_receipts_owner_guard")
        conn.execute("INSERT INTO public.ledger_settlement_receipts (provider, stage, reference, currency, amount_minor, "
                     "received_on, source, actor_user_id, grant_id) VALUES ('stripe', 'hyperchat_control', 'UTRCTRL', "
                     "'USD', 5, current_date, 'owner_passkey', gen_random_uuid(), gen_random_uuid())")
    assert _count("ledger_settlement_receipts") == 0


def test_the_settlement_policy_is_owner_set_only_the_app_cannot_update_it():
    with db() as conn, pytest.raises(REFUSED):
        conn.execute("UPDATE public.ledger_settlement_policy SET receipt_grace_days = 99")


def test_a_receipt_without_its_settlement_is_unexpected_until_the_settlement_is_imported(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    settlement = _ref("setl_")
    got = importer.receipt(settlement_ref=settlement, reference=_ref("UTRB"), amount=9764)
    assert got["result"] == "recorded" and _receipt_rows(settlement) == [("unexpected_receipt", 9764)]
    with db() as conn:
        assert conn.execute("SELECT o_class FROM public.ledger_settlement_reconciliations_list('razorpay', true)"
                            ).fetchall() == [("unexpected_receipt",)]
    importer([_line(_ref("pay_"), pid, 10000, fee=200, tax=36, settlement=settlement)])  # net 9764
    assert _receipt_rows(settlement)[0][0] == "accounted"
    assert _recon("razorpay", settlement) == [("bank_credit", "matched", 9764, 9764, 0)]
    gone = importer.receipt(settlement_ref=settlement, reference=_ref("UTRC"), amount=0, supersedes=got["receipt_id"])
    assert gone["result"] == "recorded" and _receipt_rows(settlement)[0][0] == "withdrawn"
    assert _recon("razorpay", settlement)[0][1] == "no_receipt"


def test_a_missing_receipt_is_late_only_after_the_grace_and_a_status_never_a_payout_effect(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    recent, old = _ref("setl_"), _ref("setl_")
    importer([_line(_ref("pay_"), pid, 10000, settlement=recent)])
    month_ago = f"{datetime.now(UTC) - timedelta(days=30):%Y-%m-%dT%H:%M:%SZ}"  # past the grace, under 60 days
    importer([_line(_ref("pay_"), pid, 10000, settlement=old, when=month_ago)])
    assert _recon("razorpay", recent)[0][1] == "no_receipt" and _recon("razorpay", old)[0][1] == "late"
    with fixture_db() as conn:  # the grace is the owner's row: 60 days is more than this settlement's age
        conn.execute("UPDATE public.ledger_settlement_policy SET receipt_grace_days = 60")
        conn.execute("SELECT public.ledger_settlement_reconcile('razorpay', %s)", (old,))
    assert _recon("razorpay", old)[0][1] == "no_receipt"
    with db() as conn:
        open_rows = conn.execute("SELECT o_class FROM public.ledger_settlement_reconciliations_list('razorpay', true)"
                                 ).fetchall()
    assert sorted(open_rows) == [("no_receipt",), ("no_receipt",)]


def test_settlement_lines_in_two_currencies_or_a_receipt_in_another_currency_are_unreconcilable(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    mixed, other = _ref("setl_"), _ref("setl_")
    importer([_line(_ref("pay_"), pid, 10000, settlement=mixed),
              _line(_ref("pay_"), "pay_TESTother" + secrets.token_hex(3), 500, settlement=mixed, currency="USD")])
    assert _recon("razorpay", mixed) == [("bank_credit", "unreconcilable", None, None, None)]
    importer([_line(_ref("pay_"), pid, 10000, settlement=other)])
    importer.receipt(settlement_ref=other, reference=_ref("UTRD"), amount=10000, currency="USD")
    assert _recon("razorpay", other) == [("bank_credit", "unreconcilable", 10000, 10000, None)]


def test_stripe_has_one_receipt_stage_until_an_arrangement_is_approved(importer):
    sid = _creator()
    rid = _rate("89.074")
    did = _stripe_paid(sid, "100", "USD", rate_id=rid, rate="89.074")
    assert _spost(did) == "recognized"
    payout = _ref("po_")
    importer([_line(_ref("txn_"), _pay_id(did), 10000, currency="USD", fee=320, settlement=payout, utr=None,
                    settled=None, status="available")], provider="stripe", fmt="stripe-itemised-1")  # net 9680 USD
    assert _recon("stripe", payout) == [("partner_received", "no_receipt", 9680, None, None)]  # no hyperchat_control stage
    importer.receipt(provider="stripe", stage="partner_received", settlement_ref=payout, reference=_ref("WIRE"),
                     currency="USD", amount=9680)
    assert _recon("stripe", payout) == [("partner_received", "matched", 9680, 9680, 0)]  # a payout.paid is not receipt


# ── shadow only, fail-closed ───────────────────────────────────────────────────────────────────────────────────────

def test_an_import_and_a_receipt_change_no_ledger_entry_payout_rule_instruction_or_seam(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    watched = ("ledger_entries", "ledger_payout_rules", "ledger_payout_instructions", "ledger_adjustments",
               "ledger_fx_provisional")

    def snapshot():
        with fixture_db() as conn:
            return [conn.execute(f"SELECT count(*) FROM public.{t}").fetchone()[0] for t in watched] + [
                conn.execute("SELECT o_eligible_net, o_held FROM public.ledger_payout_figures(%s, now())",
                             (sid,)).fetchone()]
    before = snapshot()
    assert importer([_line(_ref("pay_"), pid, 10000)])[0]["result"] == "imported"
    assert importer.receipt(settlement_ref="setl_TEST1", reference=_ref("UTRE"), amount=9000)["result"] == "recorded"
    assert snapshot() == before
    with fixture_db() as conn, pytest.raises(psycopg.errors.FeatureNotSupported):  # 0072's seam keeps refusing
        conn.execute("SELECT public.ledger_settlement_record(gen_random_uuid(), 'setl_x')")


# 0098 (A1): the only readers outside the family, by exact signature. They write FX settlement records only (and a
# difference's fx entry and alert); test_ledger_fx_settlement_db pins that they touch no payout table, rule or function.
FX_SETTLEMENT_READERS = ("ledger_fx_settle(uuid)", "ledger_fx_settle_pending(integer)")
# 0155: the admin's read-only view of a settlement's lines; it returns them and writes or authorizes nothing
ADMIN_SETTLEMENT_READERS = ("ledger_admin_settlement_lines(uuid, text, text, integer, integer)",)
# 0122 (owner Q-133, Q-135): a BLOCK (the evidence no longer agrees with the record: the account is held) and what a
# refund really cost HyperChat. Neither authorizes a payout; test_ledger_fx_shares_db pins what each does.
FINAL_RATE_READERS = ("ledger_fx_evidence_state(uuid)", "ledger_fx_refund_settle(uuid)",
                      # its two rules for which evidence counts: true or false, and they write nothing
                      "ledger_fx_line_usable(bigint)", "ledger_fx_settlement_usable(bigint)")
HISTORY_READER = "admin_closed_history(timestamp with time zone, timestamp with time zone)"


def test_no_function_outside_the_settlement_family_reads_the_settlement_tables():
    """A settlement, a receipt or a reconciliation never authorizes a creator or agency payout. Nothing reads them today
    (0075's eligibility is its own rules); a later payout PR may add a BLOCK on them, never an authorization, and edits
    this guard in the same reviewed change. 0098 (A1) did so for its two FX settlement writers only: they record the
    actual settlement rate and authorize nothing. 0122 adds a block and the cost of a refund. 0114 adds the administrators' history: it answers when and by whom
    something was recorded, has no column for an amount or a reference, and no database function may use it, so no
    payout decision can rest on it. 0155 adds the admin's read of the lines, which only returns them. Any other
    reader still fails here."""
    with fixture_db() as conn:
        readers = conn.execute("SELECT p.proname || '(' || oidvectortypes(p.proargtypes) || ')' FROM pg_proc p "
                               "WHERE p.pronamespace = 'public'::regnamespace "
                               "AND p.proname NOT LIKE 'ledger\\_settlement\\_%%' "
                               "AND p.prosrc ~* 'ledger_settlement_(batches|states|lines|line_states|matches|receipts|"
                               "reconciliations|policy|sync_requests|documents|transfers|transfer_payouts|"
                               "transfer_deductions|transfer_retentions|retention_classes)\\M'").fetchall()
        history = conn.execute("SELECT pg_get_function_result(%s::regprocedure), provolatile::text, (SELECT count(*) "
                               "FROM pg_proc WHERE prosrc ~* 'admin_closed_history') FROM pg_proc WHERE oid = "
                               "%s::regprocedure", (f"public.{HISTORY_READER}",) * 2).fetchone()
    assert sorted(r[0] for r in readers) == sorted((*FX_SETTLEMENT_READERS, *FINAL_RATE_READERS,
                                                    *ADMIN_SETTLEMENT_READERS, HISTORY_READER))
    assert history == ("TABLE(created_at timestamp with time zone, action text, actor_user_id uuid, actor_type text, "
                       "creator_id uuid, proof text)", "s", 0)  # 0156: proof is a fixed code


def test_checker_l8_catches_a_match_that_names_no_real_recognition(importer):
    sid = _creator()
    _, pid = _inr_donation(sid)
    importer([_line(_ref("pay_"), pid, 10000)])
    assert _check()["invariants"]["L8"]["ok"]
    with fixture_db() as conn:  # a forged newer match pointing at a ledger entry that is not this payment's
        line = conn.execute("SELECT id FROM public.ledger_settlement_lines").fetchone()[0]
        other = conn.execute("SELECT id, donation_id FROM public.ledger_entries WHERE component = 'creator' "
                             "LIMIT 1").fetchone()
        conn.execute("INSERT INTO public.ledger_settlement_matches (line_id, class, donation_id, ledger_entry_id, "
                     "expected_inr_paise, settled_inr_paise, diff_paise) VALUES (%s, 'exact', %s, %s, 1, 1, 0)",
                     (line, other[1], other[0]))
    report = _check()
    assert not report["invariants"]["L8"]["ok"] and report["invariants"]["L8"]["count"] == 1 and not report["ok"]
