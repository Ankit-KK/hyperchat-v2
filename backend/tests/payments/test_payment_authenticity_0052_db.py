"""Payment authenticity P2 (migration 0052) on PostgreSQL: the SQL integrity parser equals the Python producer on
every corpus body (the strict shadow equality P3 measures), and the shadow comparison run by the real webhook route
against the real database raises nothing when the database agrees and alerts when it does not, never changing the
answer. Synthetic rows only (authtest-*)."""

import json

import pytest

from app.payments import shadow
from tests.integration import NEVER_TOUCH, db, fixture_db, requires_db
from tests.payments.fakes import integrity_body, sign
from tests.payments.integrity_corpus import CORPUS
from tests.integration import make_streamer
from tests.payments.test_payments_db import (  # noqa: F401 (fixtures)
    D, W, checkout, client, donation, rz_env, secret, webhook,
)

pytestmark = requires_db


def test_the_sql_parser_equals_integrity_parse_on_every_corpus_body():
    """Register test 23's parser half / P0 §4.2 "SQL rows behave like Python rows": field for field, None and NULL
    included, types included (a bool is never an int)."""
    with db("hyperchat_app") as conn:
        differ = {}
        for name, raw in CORPUS.items():
            got = conn.execute("SELECT public.razorpay_integrity_parse(%s)", (raw,)).fetchone()[0]
            want = shadow.python_evidence(raw)
            if shadow.divergences([], [], want, got):
                differ[name] = (want, got)
    assert differ == {}, json.dumps(differ, default=str)[:4000]


def _clean_shadow() -> None:
    """Scratch only: remove the provisioned test secret, its append-only audit rows (the owner lifts the guard for one
    transaction) and this file's divergence alerts. Synthetic donations and evidence go with cleanup_synthetic_rows."""
    with fixture_db() as conn:
        name = conn.execute("SELECT current_database()").fetchone()[0]
        assert name not in NEVER_TOUCH and name != "hyperchat_dev", name
        with conn.transaction():
            conn.execute("DELETE FROM public.payment_webhook_secrets")
            conn.execute("ALTER TABLE public.payment_security_events DISABLE TRIGGER payment_security_events_guard")
            conn.execute("DELETE FROM public.payment_security_events")
            conn.execute("ALTER TABLE public.payment_security_events ENABLE TRIGGER payment_security_events_guard")
            conn.execute("DELETE FROM public.system_alerts WHERE context->>'kind' = 'payment_shadow_divergence' "
                         "AND context->>'event_id' LIKE 'authtest-shadow-%%'")


def _post(client, raw: bytes, event_id: str, key: str | None = None):
    signature = sign(key or secret(client, "PRIMARY_WEBHOOK_SECRET"), raw)
    return client.post(W, content=raw, headers={"x-razorpay-signature": signature, "x-razorpay-event-id": event_id,
                                                "content-type": "application/json"})


OTHER = "authtest_other_secret_0001"


def _alerts(event_id: str) -> list[str]:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT message FROM public.system_alerts WHERE context->>'kind' = "
                                           "'payment_shadow_divergence' AND context->>'event_id' = %s ORDER BY "
                                           "created_at", (event_id,))]


def test_the_shadow_on_the_real_route_agrees_alerts_on_a_wrong_secret_and_never_changes_the_answer(client):
    """With the api.env secret provisioned as the database's current secret, a signed refund webhook gives the same
    answer with the shadow on as off and raises no alert. Since 0053 the database's secret is the authority: with
    another secret there (and the webhook signed with it) the answer is still the same, and one
    payment_shadow_divergence alert names the signer mismatch with the stale api.env secret."""
    env_secret = secret(client, "PRIMARY_WEBHOOK_SECRET")
    service = client.app_state.payments
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.payment_webhook_secrets")
        conn.execute("INSERT INTO public.payment_webhook_secrets (account, slot, secret, environment, created_by) "
                     "VALUES ('primary', 'current', %s, 'test', 'authtest-shadow')", (env_secret,))
    try:
        raw = integrity_body("refund.created", ref="rfnd_SHADOWA", payment_id="pay_SHADOWA", order_id="order_SHADOWA")
        service.db_shadow = True
        on = _post(client, raw, "authtest-shadow-a")
        assert _alerts("authtest-shadow-a") == []
        with fixture_db() as conn:
            conn.execute("DELETE FROM public.payment_webhook_secrets")
            conn.execute("INSERT INTO public.payment_webhook_secrets (account, slot, secret, environment, created_by) "
                         "VALUES ('primary', 'current', %s, 'test', 'authtest-shadow')", (OTHER,))
        raw_b = integrity_body("refund.created", ref="rfnd_SHADOWB", payment_id="pay_SHADOWB", order_id="order_SHADOWB")
        on_b = _post(client, raw_b, "authtest-shadow-b", OTHER)
        assert _alerts("authtest-shadow-b") == ["signer_mismatch"]
        service.db_shadow = False
        raw_c = integrity_body("refund.created", ref="rfnd_SHADOWC", payment_id="pay_SHADOWC", order_id="order_SHADOWC")
        off = _post(client, raw_c, "authtest-shadow-c", OTHER)
        assert _alerts("authtest-shadow-c") == []
        assert (on.status_code, on.json()) == (on_b.status_code, on_b.json()) == (off.status_code, off.json())
    finally:
        service.db_shadow = False
        _clean_shadow()


@pytest.mark.parametrize("role", ["hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
                                  "hyperchat_readonly"])
def test_only_the_api_role_may_call_the_signer_and_parser(role):
    import psycopg
    with db(role) as conn:
        for sql in ("SELECT public.razorpay_webhook_signer('\\x7b7d'::bytea, NULL)",
                    "SELECT public.razorpay_integrity_parse('\\x7b7d'::bytea)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)


def test_with_the_shadow_on_a_signed_capture_still_completes_and_status_tokens_still_decide(client):
    """Owner 2026-11-30 regression (items 6 and 7): with the shadow comparison on and the database holding the
    api.env secret, a test-mode checkout's signed payment.captured webhook completes the donation exactly as today,
    raises no divergence alert, and the status poll still accepts only the donor's own token; a bad signature is
    still refused. (Off-shadow coverage: test_payments_db, test_payments_api, tests/uploads.)"""
    service = client.app_state.payments
    with fixture_db() as conn:
        conn.execute("DELETE FROM public.payment_webhook_secrets")
        conn.execute("INSERT INTO public.payment_webhook_secrets (account, slot, secret, environment, created_by) "
                     "VALUES ('primary', 'current', %s, 'test', 'authtest-shadow')",
                     (secret(client, "PRIMARY_WEBHOOK_SECRET"),))
    try:
        service.db_shadow = True
        make_streamer("authtest-shadow-pay")
        out = checkout(client, "authtest-shadow-pay")
        payment = client.fake.captured(out["razorpay_order_id"], 10000)
        r = webhook(client, "payment.captured", out, payment.id, event_id="authtest-shadow-cap")
        assert (r.status_code, r.json()) == (200, {"status": "completed"})
        assert donation(out["order_id"])["payment_status"] == "success"
        assert _alerts("authtest-shadow-cap") == []
        url = f"{D}/{out['order_id']}/status"
        assert client.get(url, headers={"x-status-token": out["status_token"]}).status_code == 200
        for headers in ({}, {"x-status-token": "0" * 64}):
            assert client.get(url, headers=headers).status_code == 404
        raw = b'{"event": "payment.captured"}'
        bad = client.post(W, content=raw, headers={"x-razorpay-signature": "0" * 64, "content-type": "application/json"})
        assert bad.status_code == 401
    finally:
        service.db_shadow = False
        _clean_shadow()
