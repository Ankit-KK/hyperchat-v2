"""Payment authenticity P2 (migration 0052) on PostgreSQL: the SQL integrity parser equals the Python producer on
every corpus body (the strict shadow equality P3 measures), and the shadow comparison run by the real webhook route
against the real database raises nothing when the database agrees and alerts when it does not, never changing the
answer. Synthetic rows only (authtest-*)."""

import json

import pytest

from app.payments import shadow
from tests.integration import db, fixture_db, requires_db
from tests.payments.fakes import integrity_body, sign
from tests.payments.integrity_corpus import CORPUS
from tests.payments.test_payments_db import W, client, rz_env, secret  # noqa: F401 (fixtures)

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


def _post(client, raw: bytes, event_id: str):
    signature = sign(secret(client, "PRIMARY_WEBHOOK_SECRET"), raw)
    return client.post(W, content=raw, headers={"x-razorpay-signature": signature, "x-razorpay-event-id": event_id,
                                                "content-type": "application/json"})


def _alerts(event_id: str) -> list[str]:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT message FROM public.system_alerts WHERE context->>'kind' = "
                                           "'payment_shadow_divergence' AND context->>'event_id' = %s ORDER BY "
                                           "created_at", (event_id,))]


def test_the_shadow_on_the_real_route_agrees_alerts_on_a_wrong_secret_and_never_changes_the_answer(client):
    """With the api.env secret provisioned as the database's current secret, a signed refund webhook gives the same
    answer with the shadow on as off and raises no alert; with another secret in the database the answer is still
    the same and one payment_shadow_divergence alert names the signer mismatch."""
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
                         "VALUES ('primary', 'current', 'authtest_other_secret_0001', 'test', 'authtest-shadow')")
        raw_b = integrity_body("refund.created", ref="rfnd_SHADOWB", payment_id="pay_SHADOWB", order_id="order_SHADOWB")
        on_b = _post(client, raw_b, "authtest-shadow-b")
        assert _alerts("authtest-shadow-b") == ["signer_mismatch"]
        service.db_shadow = False
        raw_c = integrity_body("refund.created", ref="rfnd_SHADOWC", payment_id="pay_SHADOWC", order_id="order_SHADOWC")
        off = _post(client, raw_c, "authtest-shadow-c")
        assert _alerts("authtest-shadow-c") == []
        assert (on.status_code, on.json()) == (on_b.status_code, on_b.json()) == (off.status_code, off.json())
    finally:
        service.db_shadow = False
        with fixture_db() as conn:
            conn.execute("DELETE FROM public.payment_webhook_secrets")


@pytest.mark.parametrize("role", ["hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
                                  "hyperchat_readonly"])
def test_only_the_api_role_may_call_the_signer_and_parser(role):
    import psycopg
    with db(role) as conn:
        for sql in ("SELECT public.razorpay_webhook_signer('\\x7b7d'::bytea, NULL)",
                    "SELECT public.razorpay_integrity_parse('\\x7b7d'::bytea)"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
