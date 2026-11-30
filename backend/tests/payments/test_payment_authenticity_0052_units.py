"""Payment authenticity P2 (migration 0052) without a database: the migration's embedded lists equal the Python
producer's, and the shadow comparison (off by default) compares only: it never changes a webhook's answer."""

import asyncio
import importlib.util
import json
from pathlib import Path

import pytest

from app.payments import integrity, shadow, verify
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
     {f: None for f in shadow.FIELDS} | {"amount_paise": 2}, ["parse_field:amount_paise"]),
    (["primary"], ["primary"], {f: None for f in shadow.FIELDS} | {"complete": True},
     {f: None for f in shadow.FIELDS} | {"complete": 1}, ["parse_field:complete"]),  # a bool is never an int
])
def test_divergences(env, db, py, sql, want):
    assert shadow.divergences(env, db, py, sql) == want


class ShadowRepo:
    def __init__(self, world, answer=None, fail=False):
        self.inner, self.answer, self.fail, self.calls = world.repo, answer, fail, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def db_shadow(self, body, signature):
        self.calls.append((body, signature))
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
    assert on == "ApiError" and len(calls) == 1 and [r["code"] for r in records] == ["signer_mismatch"]
