"""Q-111 / migration 0134 on PostgreSQL 17: confirming a queued refund and resolving a captured payment need a passkey
approval of exactly that case, amount and outcome, through the real API, verifier and definers."""

import re
import secrets
import threading
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from tests.integration import (
    DOMAIN,
    db,
    drop_synthetic_refund_confirmations,
    fixture_db,
    new_browser,
    requires_db,
    signed_in,
    wipe_alerts,
)
from tests.payments.test_accounting_db import _evidence
from tests.stepup.session_recheck import CASES, ENDED, Op
from tests.stepup.test_mfa_api import ceremony, consumed, enroll
from tests.stepup.test_stepup_enforcement_db import set_enforcement

pytestmark = [requires_db, pytest.mark.usefixtures("passkeys", "alerts")]
CONFIRM, RESOLVE = "payment.refund.confirm", "payment.capture.resolve"
KIND = "captured_without_donation_resolved"
GRANT = "x-step-up-grant"


@pytest.fixture
def alerts(env, strict_scratch_db):
    def wipe() -> None:
        with fixture_db() as conn:  # a confirmation names its alert
            drop_synthetic_refund_confirmations(conn, conn.info.dbname)
        wipe_alerts()
    wipe()
    yield
    wipe()


class Case:
    """A captured payment waiting for its refund, as the signed webhook receiver records it."""

    def __init__(self, provider: str = "razorpay", **over) -> None:
        self.pid = {"razorpay": "pay_TEST", "stripe": "pi_TEST"}[provider] + secrets.token_hex(6)
        context = {"payment_id": self.pid, "order_id": "order_TEST134", "account": "primary", "amount_paise": 25000,
                   "currency": "INR", **({"provider": provider} if provider != "razorpay" else {}), **over}
        context = {k: v for k, v in context.items() if v is not None}
        with fixture_db() as conn:
            self.alert = conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) VALUES "
                                      "('payments', 'critical', 'refund_required', %s) RETURNING id::text",
                                      (Jsonb({"kind": "captured_without_donation", **context}),)).fetchone()[0]
        self.case = {"account": context.get("account"), "alert_id": self.alert, "amount_minor": context.get("amount_paise"),
                     "currency": context.get("currency"), "donation_id": None, "order_id": context.get("order_id"),
                     "provider": provider, "refunded_minor": 0}

    def body(self, action: str) -> dict:
        return ({"reason": "refunded in the dashboard", "reference": "rfnd_TEST134"} if action == CONFIRM
                else {"reason": "refunded", "refund_id": "rfnd_TEST134"})

    def params(self, action: str, body: dict | None = None, **over) -> dict:
        body = body or self.body(action)
        outcome = ({"reason": body["reason"], "reference": body["reference"]} if action == CONFIRM
                   else {"resolution": body["reason"], "refund_id": body.get("refund_id")})
        return {**self.case, **outcome, **over}

    def path(self, action: str) -> str:
        return "/api/v1/admin/payments/" + (f"refund-queue/{self.pid}/confirm" if action == CONFIRM
                                            else f"captured-without-donation/{self.pid}/resolve")

    def written(self) -> tuple[list, list]:
        """((administrator, grant) of its confirmations, the same of its resolutions)."""
        with fixture_db() as conn:
            return (conn.execute("SELECT actor_user_id::text, grant_id::text FROM public.payment_refund_confirmations "
                                 "WHERE payment_id = %s", (self.pid,)).fetchall(),
                    conn.execute("SELECT context ->> 'actor_user_id', context ->> 'grant_id' FROM public.system_alerts "
                                 "WHERE context ->> 'kind' = %s AND context ->> 'payment_id' = %s",
                                 (KIND, self.pid)).fetchall())


class Admin:
    def __init__(self, app, local: str = "boss") -> None:
        self.email = f"q111-{local}-{secrets.token_hex(3)}{DOMAIN}"
        self.b = new_browser(app)
        self.h = signed_in(self.b, self.email, role="admin")
        self.auth = enroll(app, self.b, self.h, self.email)
        self.id = self.b.get("/api/v1/auth/session").json()["user"]["id"]

    def grant(self, action: str, case: Case, params: dict | None = None) -> str:
        return ceremony(self.b, self.h, self.auth, action, f"payment:{case.pid}", params or case.params(action))["grant_id"]

    def post(self, action: str, case: Case, grant: str | None = None, body: dict | None = None):
        return self.b.post(case.path(action), json=body or case.body(action),
                           headers={**self.h, **({GRANT: grant} if grant else {})})


both_actions = pytest.mark.parametrize("action", [CONFIRM, RESOLVE])


@both_actions
def test_one_approval_records_its_own_administrator_once(app, action):
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case)
    r = admin.post(action, case, grant)
    assert r.status_code == 200, r.text
    mine = [(admin.id, grant)]
    assert case.written() == ((mine, []) if action == CONFIRM else ([], mine)) and consumed(grant)
    again = admin.post(action, case, grant)  # the case is closed: the answer comes before the grant is looked at
    assert again.status_code == (409 if action == CONFIRM else 404) and sum(map(len, case.written())) == 1


@both_actions
def test_without_an_approval_both_enforcement_states_refuse(app, action):
    admin, case = Admin(app), Case()
    r = admin.post(action, case)
    assert r.status_code == 403 and r.json()["reason"] == "step_up_required"
    assert r.json()["step_up"] == {"action": action, "target": f"payment:{case.pid}", "params": case.params(action)}
    call = ("SELECT o_result FROM public.payment_refund_confirm(%s, 'a reason', 'rfnd_TEST134')" if action == CONFIRM else
            "SELECT o_result FROM public.payment_capture_resolve(%s, 'refunded', 'rfnd_TEST134')")
    with db() as conn:  # the database refuses by itself, in draft too
        assert conn.execute(call, (case.pid,)).fetchone()[0] == "step_up_required"
    set_enforcement("active")
    try:
        assert admin.post(action, case).status_code == 403
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db() as conn:
            conn.execute(call, (case.pid,))
    finally:
        set_enforcement("draft")
    assert case.written() == ([], [])


@both_actions
@pytest.mark.parametrize("over", [{"amount_minor": 24999}, {"amount_minor": None}, {"currency": "USD"},
                                  {"account": "secondary"}, {"alert_id": str(uuid.uuid4())}, {"order_id": "order_OTHER"},
                                  {"provider": "stripe"}, {"refunded_minor": 1}, {"donation_id": str(uuid.uuid4())}],
                         ids=lambda o: next(iter(o)) + "-" + str(next(iter(o.values())))[:6])
def test_an_approval_of_other_financial_details_does_not_fit(app, action, over):
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case, case.params(action, **over))
    r = admin.post(action, case, grant)
    assert r.status_code == 403 and r.json()["reason"] == "step_up_refused"
    assert case.written() == ([], []) and not consumed(grant)


@both_actions
def test_an_approval_fits_only_its_payment_its_action_and_its_outcome(app, action):
    admin, case, other = Admin(app), Case(), Case()
    wrong = RESOLVE if action == CONFIRM else CONFIRM
    changed = ([{"reason": "another reason", "reference": "rfnd_TEST134"},
                {"reason": "refunded in the dashboard", "reference": "rfnd_OTHER"}] if action == CONFIRM else
               [{"reason": "refunded", "refund_id": "rfnd_OTHER"}, {"reason": "not_charged"}, {"reason": "duplicate"}])
    good = admin.grant(action, case)
    for r in (admin.post(action, other, good), admin.post(wrong, case, good),
              *(admin.post(action, case, good, body) for body in changed)):
        assert r.status_code == 403 and r.json()["reason"] == "step_up_refused", r.text
    assert case.written() == other.written() == ([], []) and not consumed(good)
    assert admin.post(action, case, good).status_code == 200  # unspent until its own case


@both_actions
def test_the_database_itself_checks_the_details_whatever_the_caller_consumed(app, action):
    """A caller that consumes a genuine grant for other details, then calls the definer: refused by the definer."""
    admin, case = Admin(app), Case()
    params = case.params(action, amount_minor=1)
    grant = admin.grant(action, case, params)
    with fixture_db() as conn:
        user, session, target, digest = conn.execute(
            "SELECT user_id, session_id, target, params_hash FROM public.stepup_grants WHERE id = %s", (grant,)).fetchone()
    call = ("SELECT * FROM public.payment_refund_confirm(%s, 'refunded in the dashboard', 'rfnd_TEST134')"
            if action == CONFIRM else "SELECT * FROM public.payment_capture_resolve(%s, 'refunded', 'rfnd_TEST134')")
    with pytest.raises(psycopg.errors.InsufficientPrivilege), db() as conn, conn.transaction():
        assert conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                            (grant, user, session, action, target, digest)).fetchone()[0] == "ok"
        conn.execute(call, (case.pid,))
    assert case.written() == ([], []) and not consumed(grant)


@both_actions
def test_another_administrators_approval_is_refused(app, action):
    admin, other, case = Admin(app), Admin(app, "other"), Case()
    theirs = other.grant(action, case)
    assert admin.post(action, case, theirs).status_code == 403
    assert case.written() == ([], []) and not consumed(theirs)


@both_actions
@pytest.mark.parametrize("change", ["role = 'user'", "is_active = false"])
def test_an_administrator_who_lost_the_role_after_approving_is_refused(app, action, change):
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case)
    with fixture_db() as conn:
        conn.execute(f"UPDATE public.users SET {change} WHERE id = %s", (admin.id,))
    assert admin.post(action, case, grant).status_code == (403 if "role" in change else 401)
    assert case.written() == ([], []) and not consumed(grant)


@both_actions
@pytest.mark.parametrize("change", ["role = 'user'", "is_active = false"])
def test_the_database_refuses_an_administrator_who_lost_the_role_whatever_the_route_did(app, action, change):
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case)
    with fixture_db() as conn:
        user, session, target, digest = conn.execute(
            "SELECT user_id, session_id, target, params_hash FROM public.stepup_grants WHERE id = %s", (grant,)).fetchone()
        conn.execute(f"UPDATE public.users SET {change} WHERE id = %s", (admin.id,))
    call = ("SELECT o_result FROM public.payment_refund_confirm(%s, 'refunded in the dashboard', 'rfnd_TEST134')"
            if action == CONFIRM else "SELECT o_result FROM public.payment_capture_resolve(%s, 'refunded', 'rfnd_TEST134')")
    with db() as conn, conn.transaction():
        used = conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                            (grant, user, session, action, target, digest)).fetchone()[0]
        got = conn.execute(call, (case.pid,)).fetchone()[0]
        assert (used, got) == ("not_admin", "step_up_required")
        raise psycopg.Rollback
    assert case.written() == ([], [])


@both_actions
@pytest.mark.parametrize("change", ["role = 'user'", "is_active = false"])
def test_losing_the_role_between_the_consumed_approval_and_the_write_is_refused(app, action, change):
    """The definer's own last check of the administrator: the approval was good when it was consumed."""
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case)
    call = ("SELECT o_result FROM public.payment_refund_confirm(%s, 'refunded in the dashboard', 'rfnd_TEST134')"
            if action == CONFIRM else "SELECT o_result FROM public.payment_capture_resolve(%s, 'refunded', 'rfnd_TEST134')")
    with fixture_db() as conn, conn.transaction():
        user, session, target, digest = conn.execute(
            "SELECT user_id, session_id, target, params_hash FROM public.stepup_grants WHERE id = %s", (grant,)).fetchone()
        assert conn.execute("SELECT public.stepup_consume(%s, %s, %s, %s, %s, %s)",
                            (grant, user, session, action, target, digest)).fetchone()[0] == "ok"
        conn.execute(f"UPDATE public.users SET {change} WHERE id = %s", (admin.id,))
        assert conn.execute(call, (case.pid,)).fetchone()[0] == "not_authorized"
        raise psycopg.Rollback
    assert case.written() == ([], [])


@both_actions
def test_a_signed_refund_between_approval_and_use_makes_the_approval_stale(app, action):
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case)
    _evidence(None, case.pid, "refund", "rfnd_" + secrets.token_hex(6), "processed", 5000)
    r = admin.post(action, case, grant)
    assert r.status_code == (409 if action == CONFIRM else 403), r.text
    assert case.written() == ([], []) and not consumed(grant)


def test_signed_refund_evidence_alone_still_closes_the_queue_item(app):
    case = Case()
    _evidence(None, case.pid, "refund", "rfnd_" + secrets.token_hex(6), "processed", 25000)
    with db("hyperchat_readonly") as conn:
        assert conn.execute("SELECT state, refunded_paise FROM public.payment_refund_queue WHERE payment_id = %s",
                            (case.pid,)).fetchone() == ("refunded", 25000)
    assert case.written() == ([], [])


@both_actions
def test_an_unknown_amount_is_bound_as_not_known_and_never_as_zero(app, action):
    admin, case = Admin(app), Case(amount_paise=None, currency=None)
    asked = admin.post(action, case).json()["step_up"]["params"]
    assert asked["amount_minor"] is None and asked["currency"] is None
    zero = admin.grant(action, case, case.params(action, amount_minor=0))
    assert admin.post(action, case, zero).status_code == 403 and case.written() == ([], [])
    assert admin.post(action, case, admin.grant(action, case)).status_code == 200


SHOWN = {  # a value the approval binds -> the field of the list the administrator reads it from
    CONFIRM: {"account": "account", "alert_id": "alert_id", "amount_minor": "captured_paise", "currency": "currency",
              "donation_id": "donation_id", "order_id": "order_id", "provider": "provider",
              "refunded_minor": "refunded_paise"},
    RESOLVE: {"account": "account", "alert_id": "id", "amount_minor": "amount_paise", "currency": "currency",
              "donation_id": "imported_donation_id", "order_id": "order_id", "provider": "provider",
              "refunded_minor": "refunded_paise"}}
LISTS = {CONFIRM: ("refund-queue", "refunds"), RESOLVE: ("captured-without-donation", "captured_without_donation")}


@both_actions
@pytest.mark.parametrize("over", [{}, {"donation_id": "11111111-1111-4111-8111-111111111111"},
                                  {"amount_paise": None, "currency": None, "account": None, "order_id": None}],
                         ids=["plain", "imported_donation", "unknown_values"])
def test_the_list_shows_every_value_of_the_case_the_approval_binds(app, action, over):
    """The screen offers an approval only when the API's values are the ones it shows, so it must have all of them."""
    admin, case = Admin(app), Case(**over)
    asked = admin.post(action, case).json()["step_up"]["params"]
    bound = {k: v for k, v in asked.items() if k not in ("reason", "reference", "resolution", "refund_id")}
    path, key = LISTS[action]
    row, = [r for r in admin.b.get(f"/api/v1/admin/payments/{path}").json()[key] if r["payment_id"] == case.pid]
    assert {k: row[SHOWN[action][k]] for k in bound} == bound  # a value bound later and not listed here fails too


@both_actions
def test_the_page_compares_exactly_the_values_the_approval_binds(action):
    """The page's builder has every name of SHOWN, each from the field SHOWN names, and the two of the outcome
    (Case.params), and nothing else."""
    source = (Path(__file__).parents[3] / "frontend/apps/admin/lib/refunds.ts").read_text(encoding="utf-8")
    builder, row, form, outcome = {
        CONFIRM: ("refundApproval", "r", "{ reason: string; reference: string }", ["...body"]),
        RESOLVE: ("captureApproval", "c", "Resolution", ["resolution: body.reason", "refund_id: body.refund_id"]),
    }[action]
    found = re.findall(rf"export const {builder} = \({row}: \w+, body: {re.escape(form)}\) => "
                       r"\(\{\n(.*?)\n\}\);", source, re.S)
    assert len(found) == 1
    built = [line.strip().removesuffix(",").removesuffix(" ?? null") for line in found[0].splitlines()]
    assert sorted(built) == sorted([f"{name}: {row}.{field}" for name, field in SHOWN[action].items()] + outcome)


def test_a_partly_refunded_capture_shows_what_its_approval_binds(app):
    admin, case = Admin(app), Case()  # the refund queue refuses such a payment (409), a resolution does not
    _evidence(None, case.pid, "refund", "rfnd_" + secrets.token_hex(6), "processed", 9000)
    asked = admin.post(RESOLVE, case).json()["step_up"]["params"]
    rows = admin.b.get("/api/v1/admin/payments/captured-without-donation").json()["captured_without_donation"]
    assert [r["refunded_paise"] for r in rows if r["payment_id"] == case.pid] == [9000] == [asked["refunded_minor"]]


def test_a_payment_whose_refund_is_confirmed_is_not_resolved_as_well(app):
    """Beyond the passkey (coordinator 2026-12-22): the two records could contradict each other."""
    admin, case = Admin(app), Case()
    early = admin.grant(RESOLVE, case)
    assert admin.post(CONFIRM, case, admin.grant(CONFIRM, case)).status_code == 200
    r = admin.post(RESOLVE, case, early)
    assert r.status_code == 409 and "already confirmed" in r.json()["error"]
    with db() as conn:  # the database's own rule
        assert conn.execute("SELECT o_result FROM public.payment_capture_resolve(%s, 'not_charged', NULL)",
                            (case.pid,)).fetchone()[0] == "already_confirmed"
    assert case.written()[1] == [] and not consumed(early)
    # it leaves the list of open captures and stays in the refund queue until the signed refund arrives
    captured = admin.b.get("/api/v1/admin/payments/captured-without-donation").json()["captured_without_donation"]
    queue = admin.b.get("/api/v1/admin/payments/refund-queue").json()["refunds"]
    assert case.pid not in {c["payment_id"] for c in captured}
    assert [(q["state"], q["account"]) for q in queue if q["payment_id"] == case.pid] == [("operator_confirmed", "primary")]


def test_a_stripe_payment_is_confirmed_but_never_resolved(app):
    admin, case = Admin(app), Case("stripe", currency="USD")
    assert admin.post(RESOLVE, case).status_code == 404
    with db() as conn:
        assert conn.execute("SELECT o_result FROM public.payment_capture_resolve(%s, 'not_charged', NULL)",
                            (case.pid,)).fetchone()[0] == "bad_request"
    body = {"reason": "asked the partner", "reference": "PARTNER-REF/1"}
    grant = admin.grant(CONFIRM, case, case.params(CONFIRM, body))
    assert admin.post(CONFIRM, case, grant, body).status_code == 200


def test_a_reference_of_the_wrong_provider_is_refused_and_keeps_the_approval(app):
    admin, case = Admin(app), Case()
    body = {"reason": "refunded", "reference": "PARTNER-REF/1"}
    grant = admin.grant(CONFIRM, case, case.params(CONFIRM, body))
    assert admin.post(CONFIRM, case, grant, body).status_code == 400 and not consumed(grant)
    assert admin.post(CONFIRM, case, body={**body, "reason": "two\nlines"}).status_code == 422


def _at_once(*calls) -> list:
    out, gate = [None] * len(calls), threading.Barrier(len(calls))

    def run(i, call):
        gate.wait(10)
        out[i] = call()
    threads = [threading.Thread(target=run, args=(i, c)) for i, c in enumerate(calls)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert all(r is not None for r in out)
    return out


@both_actions
def test_the_same_approval_used_twice_at_once_records_once(app, action):
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case)
    codes = sorted(r.status_code for r in _at_once(*[lambda: admin.post(action, case, grant)] * 2))
    assert codes[0] == 200 and codes[1] in (403, 404, 409) and sum(map(len, case.written())) == 1


def test_a_confirmation_and_a_resolution_at_once_leave_one_record(app):
    admin, other, case = Admin(app), Admin(app, "other"), Case()
    first, second = admin.grant(CONFIRM, case), other.grant(RESOLVE, case)
    codes = sorted(r.status_code for r in _at_once(lambda: admin.post(CONFIRM, case, first),
                                                   lambda: other.post(RESOLVE, case, second)))
    assert codes[0] == 200 and codes[1] in (404, 409) and sum(map(len, case.written())) == 1


def test_the_general_alert_writer_no_longer_closes_a_captured_payment(app):
    """A resolution has one writer: payment_capture_resolve."""
    case = Case()
    context = Jsonb({"payment_id": case.pid, "reason": "refunded", "refund_id": "rfnd_X", "actor_user_id": str(uuid.uuid4())})
    for role in ("hyperchat_app", "hyperchat_worker"):
        with pytest.raises(psycopg.errors.InvalidParameterValue), db(role) as conn:
            conn.execute("SELECT public.system_alert_record(%s, 'payments', 'refunded', %s)", (KIND, context))
    assert case.written() == ([], [])


def test_only_the_api_role_may_call_them_and_the_old_signature_is_gone(app):
    with fixture_db() as conn:
        assert conn.execute("SELECT array_agg(oid::regprocedure::text ORDER BY oid::regprocedure::text) FROM pg_proc WHERE proname IN "
                            "('payment_refund_confirm', 'payment_capture_resolve')").fetchone()[0] == [
            "payment_capture_resolve(text,text,text)", "payment_refund_confirm(text,text,text)"]
        holders = conn.execute(
            "SELECT DISTINCT r.rolname FROM pg_roles r, unnest(ARRAY['public.payment_refund_confirm(text,text,text)', "
            "'public.payment_capture_resolve(text,text,text)']) f WHERE r.rolname LIKE 'hyperchat%' "
            "AND r.rolname NOT IN ('hyperchat_owner', 'hyperchat_migrator') AND has_function_privilege(r.rolname, f, "
            "'EXECUTE')").fetchall()
    assert holders == [("hyperchat_app",)]


def test_the_hourly_limit_of_resolutions_stays_and_returns_the_approval(app):
    admin, case = Admin(app), Case()
    with fixture_db() as conn:
        conn.execute("INSERT INTO public.system_alerts (source, severity, message, context) SELECT 'payments', 'info', "
                     "'duplicate', jsonb_build_object('kind', %s::text, 'payment_id', 'pay_LIMIT' || i) "
                     "FROM generate_series(1, 200) i", (KIND,))
    grant = admin.grant(RESOLVE, case)
    assert admin.post(RESOLVE, case, grant).status_code == 429 and not consumed(grant) and case.written() == ([], [])


# ── the administrator's session (owner 2026-12-23) ──────────────────────────────────────────────────────────────────

DIRECT = {CONFIRM: "SELECT o_result FROM public.payment_refund_confirm(%s, 'refunded in the dashboard', 'rfnd_TEST134')",
          RESOLVE: "SELECT o_result FROM public.payment_capture_resolve(%s, 'refunded', 'rfnd_TEST134')"}


def _op(app, action: str) -> Op:
    admin, case = Admin(app), Case()
    lock = f"'hyperchat:refund:{case.pid}'" if action == CONFIRM else f"'hyperchat:alert-rate:{KIND}'"
    return Op(admin.grant(action, case), lambda conn: conn.execute(DIRECT[action], (case.pid,)).fetchone()[0],
              lambda: sum(map(len, case.written())), "confirmed" if action == CONFIRM else "resolved",
              "not_queued" if action == CONFIRM else "not_found",
              lock=f"pg_advisory_xact_lock(hashtextextended({lock}, 0))")


@both_actions
@pytest.mark.parametrize("case", CASES)
def test_the_session_of_the_approval_is_checked_again_right_before_the_write(app, action, case):
    CASES[case](_op(app, action))


@both_actions
@pytest.mark.parametrize("ended", ENDED)
def test_the_api_refuses_an_administrator_whose_session_has_ended(app, action, ended):
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case)
    with fixture_db() as conn:
        conn.execute(f"UPDATE public.sessions SET {ENDED[ended]} WHERE user_id = %s", (admin.id,))
    assert admin.post(action, case, grant).status_code == 401
    assert case.written() == ([], []) and not consumed(grant)


@both_actions
def test_an_approval_consumed_earlier_is_refused_by_the_api(app, action):
    admin, case = Admin(app), Case()
    grant = admin.grant(action, case)
    op = Op(grant, lambda conn: "", lambda: 0, "", "")
    with db() as conn:
        assert op.consume(conn) == "ok"  # committed alone
    assert admin.post(action, case, grant).status_code == 403
    assert case.written() == ([], [])
