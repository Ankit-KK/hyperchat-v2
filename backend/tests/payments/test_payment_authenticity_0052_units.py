"""Payment authenticity P2 (migration 0052) without a database: the migration's embedded lists equal the Python
producer's, and the shadow comparison (off by default) compares only: it never changes a webhook's answer."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from app.payments import integrity, razorpay, shadow, verify
from app.payments import service as service_module
from app.public import pricing
from tests.payments.fakes import integrity_body, sign, webhook_body
from tests.payments.test_payments_api import World

VERSIONS = Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions"


def _m0052():
    (path,) = VERSIONS.glob("0052_*.py")
    spec = importlib.util.spec_from_file_location("_m0052_units", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_sql_parser_embeds_exactly_the_python_producers_lists():
    m = _m0052()
    assert m.DISPUTE_EVENTS == integrity.DISPUTE_EVENTS and m.REFUND_EVENTS == integrity.REFUND_EVENTS
    assert frozenset(m.PHASES) == integrity.PHASES and m.EPOCH_MAX == integrity._EPOCH_MAX
    assert frozenset(m.SNAPSHOT_CURRENCIES) == frozenset(pricing.EXCHANGE_RATES_TO_INR) == verify.PRODUCER_CURRENCIES
    assert {r.strip() for r in m.EVERYONE.split(",")} == {*verify.RUNTIME_ROLES, "PUBLIC"}  # every revoke covers all
    assert m.ACCOUNTS == "('primary')"  # app.core.config.RAZORPAY_ACCOUNTS
    assert m.INT_DIGITS == razorpay.INT_DIGITS  # the longest JSON integer either reads as an integer
    assert set(shadow.FIELDS) == set(integrity.Evidence.__dataclass_fields__)


def test_python_evidence_is_the_sql_parsers_shape():
    raw = integrity_body("payment.dispute.lost", ref="disp_U1", payment_id="pay_U1", order_id="order_U1")
    got = shadow.python_evidence(raw)
    assert got["respond_by"] == 1_800_600_000 and got["provider_event_at"] == 1_800_000_000
    assert got["kind"] == "dispute" and got["status"] == "lost" and got["complete"] is True
    assert shadow.python_evidence(webhook_body("payment.captured", "order_U1", "pay_U1", 100)) is None
    assert shadow.python_evidence(b"not json") is None and shadow.python_evidence(b"[1]") is None


@pytest.mark.parametrize("env, db, py, sql, want", [
    (["primary"], ["primary"], None, None, []),
    (["primary"], [], None, None, ["signer_mismatch"]),
    ([], ["primary"], None, None, ["signer_mismatch"]),
    (["primary"], None, None, None, ["signer_not_configured"]),
    (["primary"], ["primary"], {"amount_paise": 1}, None, ["parse_presence"]),
    (["primary"], ["primary"], {f: None for f in shadow.FIELDS} | {"amount_paise": 1},
     {f: None for f in shadow.FIELDS} | {"amount_paise": 2}, ["parse_field_amount_paise"]),
    (["primary"], ["primary"], {f: None for f in shadow.FIELDS} | {"complete": True},
     {f: None for f in shadow.FIELDS} | {"complete": 1}, ["parse_field_complete"]),  # a bool is never an int
])
def test_divergences(env, db, py, sql, want):
    assert shadow.divergences(env, db, py, sql) == want


class ShadowRepo:
    def __init__(self, world, answer=None, fail=False):
        self.inner, self.answer, self.fail, self.calls = world.repo, answer, fail, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def db_shadow(self, body, signature, parse=True):
        self.calls.append((body, signature, parse))
        if self.fail:
            raise RuntimeError("database down")
        return self.answer


class ShadowAlerts:
    def __init__(self, inner):
        self.inner, self.records = inner, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def record(self, **kw):
        self.records.append(kw)
        return "id"


def _run(world, *, shadow_on, answer=None, fail=False, raw=None, signature=None):
    raw = raw or json.dumps({"event": "order.paid", "payload": {}}).encode()
    signature = signature if signature is not None else sign(world.secret("PRIMARY_WEBHOOK_SECRET"), raw)
    service = world.service()
    repo, alerts = ShadowRepo(world, answer, fail), ShadowAlerts(world.alerts)
    service.repo, service.alerts, service.db_shadow = repo, alerts, shadow_on
    try:
        out = asyncio.run(service.webhook(raw, signature, "evt_SHADOW1", None))
    except Exception as exc:  # noqa: BLE001 - the answer, whatever it is
        out = type(exc).__name__
    return out, repo.calls, alerts.records


def test_the_shadow_is_off_by_default_and_never_queried_then():
    world = World()
    assert world.service().db_shadow is False and world.settings.payment_db_shadow_enabled is False
    out, calls, records = _run(world, shadow_on=False)
    assert calls == [] and records == []
    assert out == _run(World(), shadow_on=True, answer=(["primary"], None))[0]


@pytest.mark.parametrize("answer, fail, reasons", [
    ((["primary"], None), False, []),                    # agrees: nothing raised
    (([], None), False, ["signer_mismatch"]),            # the database refuses what api.env accepts
    ((None, None), False, ["signer_not_configured"]),
    ((["primary"], {"kind": "refund"}), False, ["parse_presence"]),
    (None, True, []),                                    # a shadow error is logged only
])
def test_the_shadow_only_compares_and_alerts_the_answer_is_unchanged(answer, fail, reasons):
    off, _, _ = _run(World(), shadow_on=False)
    on, calls, records = _run(World(), shadow_on=True, answer=answer, fail=fail)
    assert on == off and len(calls) == 1
    assert [r["code"] for r in records] == reasons[:1]
    assert all(r["kind"] == "payment_shadow_divergence" and r["event_id"] == "evt_SHADOW1" for r in records)


def test_a_bad_signature_is_still_refused_with_the_shadow_on_even_if_the_database_would_accept():
    world = World()
    on, calls, records = _run(world, shadow_on=True, answer=(["primary"], None), signature="0" * 64)
    assert on == "ApiError" and [c[2] for c in calls] == [False] and [r["code"] for r in records] == ["signer_mismatch"]


@pytest.mark.parametrize("answer", [([], None), (None, None)])
def test_an_unsigned_caller_gets_no_parser_run_and_raises_no_alert(answer):
    """Anyone can post an unsigned body: the database is asked only whether it would sign it (no parser run), and
    an agreeing refusal, or no secret configured, records nothing."""
    on, calls, records = _run(World(), shadow_on=True, answer=answer, signature="0" * 64)
    assert on == "ApiError" and [c[2] for c in calls] == [False] and records == []


# ── the one intended behaviour change: strict anchors and strict JSON on the webhook path (0052 parity) ──

@pytest.mark.parametrize("pattern, good", [
    (razorpay.ORDER_ID, "order_A1"), (razorpay.PAYMENT_ID, "pay_A1"), (razorpay.CURRENCY, "INR"),
    (razorpay._HEX_SHA256, "a" * 64), (integrity._REF["dispute"], "disp_A1"), (integrity._REF["refund"], "rfnd_A1"),
    (integrity._REASON, "chargeback_fraud"), (integrity._CURRENCY, "INR"), (service_module._EVENT_ID, "evt_A1"),
])
def test_id_reason_and_currency_patterns_refuse_a_trailing_newline(pattern, good):
    assert pattern.match(good) and not pattern.match(good + "\n") and not pattern.match(good + "\n\n")


def test_a_trailing_newline_in_a_signed_body_is_no_longer_evidence_and_a_list_status_no_longer_crashes():
    raw = integrity_body("payment.dispute.lost", ref="disp_N1", payment_id="pay_N1", order_id="order_N1")
    body = json.loads(raw)
    body["payload"]["dispute"]["entity"]["id"] = "disp_N1\n"
    assert integrity.parse("payment.dispute.lost", body) is None
    body = json.loads(raw)
    body["payload"]["dispute"]["entity"]["status"] = ["lost"]  # was TypeError (unhashable) -> 500
    body["payload"]["dispute"]["entity"]["phase"] = {"x": 1}
    e = integrity.parse("payment.dispute.lost", body)
    assert e.status == "lost" and e.phase is None and e.complete is False


@pytest.mark.parametrize("raw", [b"\xef\xbb\xbf{}", "{}".encode("utf-16"), b'{"a": NaN}', b'{"a": -Infinity}',
                                 b'{"a": "\ud800"}', b'{"\udc00": 1}', b'{"a": "x\u0000"}', b'{"a": "\xff"}',
                                 b"[" * (razorpay.MAX_DEPTH + 1) + b"]" * (razorpay.MAX_DEPTH + 1),
                                 b"[" * 100_000 + b"]" * 100_000],
                         ids=["bom", "utf16", "nan", "infinity", "high-surrogate", "low-surrogate-key", "nul",
                              "invalid-utf8", "nested-max-plus-1", "nested-100000"])
def test_webhook_json_refuses_what_postgresql_jsonb_refuses(raw):
    with pytest.raises(ValueError):
        razorpay.webhook_json(raw)


def test_the_depth_limit_is_ours_not_the_interpreters():
    """MAX_DEPTH nested containers (the outermost is depth 1) read; one more is refused, objects as arrays, on every
    Python (3.14's decoder parses 100,000 levels without a RecursionError)."""
    n = razorpay.MAX_DEPTH
    assert razorpay.webhook_json(b"[" * n + b"]" * n) is not None
    assert razorpay.webhook_json(b'{"a": ' * (n - 1) + b"{}" + b"}" * (n - 1)) is not None
    for raw in (b"[" * (n + 1) + b"]" * (n + 1), b'{"a": ' * n + b"{}" + b"}" * n,
                b'{"a": ' * (n - 1) + b"[1, [2]]" + b"}" * (n - 1)):
        with pytest.raises(ValueError, match="nested too deeply"):
            razorpay.webhook_json(raw)


def test_webhook_json_keeps_everything_else():
    assert razorpay.webhook_json(b'{"a": "\ud83d\ude00", "b": 1e999, "c": -0}') == {"a": "\U0001f600",
                                                                                     "b": float("inf"), "c": 0}
    big = razorpay.webhook_json(b'{"n": ' + b"9" * 4301 + b', "m": ' + b"9" * 4300 + b"}")
    assert isinstance(big["n"], float) and big["m"] == int("9" * 4300)  # too long for int(): not an integer


def test_the_route_answers_400_for_a_signed_body_postgresql_would_refuse():
    world = World()
    for raw in (b"\xef\xbb\xbf" + json.dumps({"event": "order.paid"}).encode(), b'{"event": "order.paid", "x": NaN}'):
        out, _, _ = _run(world, shadow_on=False, raw=raw)
        assert out == "ApiError"


def test_a_signed_captured_body_with_a_paired_surrogate_emoji_in_notes_is_still_accepted():
    """The surrogate check refuses only UNPAIRED surrogates: a real-shaped payment.captured body whose notes carry
    an emoji, escaped as a surrogate pair (json.dumps' default) or sent as raw UTF-8, reads and is answered exactly
    as the same body without it."""
    plain = json.loads(webhook_body("payment.captured", "order_EMOJI1", "pay_EMOJI1", 10000))
    emoji = json.loads(json.dumps(plain))
    emoji["payload"]["payment"]["entity"]["notes"] = {"message": "\U0001f389 thanks"}
    escaped = json.dumps(emoji).encode()  # ensure_ascii: \ud83c\udf89
    assert b"\ud83c\udf89" in escaped
    raw_utf8 = json.dumps(emoji, ensure_ascii=False).encode()
    for raw in (escaped, raw_utf8):
        assert razorpay.webhook_json(raw)["payload"]["payment"]["entity"]["notes"]["message"] == "\U0001f389 thanks"
    answers = [_run(World(), shadow_on=False, raw=raw)[0] for raw in (json.dumps(plain).encode(), escaped, raw_utf8)]
    assert answers[0] != "ApiError" and answers[0] == answers[1] == answers[2], answers
