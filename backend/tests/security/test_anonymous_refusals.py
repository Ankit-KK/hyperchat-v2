"""Refusals anyone can trigger without signing in write a bounded number of log lines (app.security.refusals, Q-63).
The real guards and limits, with the database limiter replaced: no PostgreSQL needed."""

import ast
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from app.core.errors import ApiError
from app.payments.service import PaymentService
from app.routers import agency, payments, signups, uploads
from app.security import refusals
from app.security.refusals import LINES, SOURCES, WINDOW_SECONDS, anonymous_refusal
from app.uploads.service import UploadLimits, UploadService
from tests.security.test_audit_fields import APP, RECOVERY

pytestmark = pytest.mark.anyio
FRONT = "https://front.example.invalid"
IP = "192.0.2.1"


class Clock:
    now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(refusals, "time", clock)
    return clock


def lines(caplog):
    return [(r.security_event, r.reason, getattr(r, "client_ip", None), getattr(r, "count", None))
            for r in caplog.records if hasattr(r, "security_event")]


class Full:
    """The database limiter, always over its limit."""
    calls = 0

    async def hit_rate_limit(self, *_):
        self.calls += 1
        return False


async def _active(_slug):
    return SimpleNamespace(id="c", slug="creator-a", media_upload_enabled=True, media_max_file_size_mb=10)


def payment_service(limiter):
    service = PaymentService.__new__(PaymentService)
    service.limiter = limiter
    return service


def upload_service(limiter):
    service = UploadService(grant_secret=None, creators=SimpleNamespace(active=_active), nonces=None, limiter=limiter,
                            store=None, limits=UploadLimits())
    service.ensure_available = lambda: None
    return service


def request(limiter, origin):
    state = SimpleNamespace(settings=SimpleNamespace(donor_tier=[FRONT]), auth=SimpleNamespace(repo=limiter),
                            payments=payment_service(limiter), uploads=upload_service(limiter), signups=object(),
                            agency_applications=object())
    headers = [(b"origin", origin.encode())] if origin else []
    return Request({"type": "http", "method": "POST", "path": "/", "headers": headers, "query_string": b"",
                    "client": (IP, 1), "app": SimpleNamespace(state=state)})


GUARDS = {
    "payment_rejected": [(payments._guard(a, origin=a != "status"), f"{a}_rate_limited")
                         for a in ("checkout", "status", "confirm")],
    "upload_rejected": [(uploads._guard(a), f"{a}_rate_limited") for a in ("grant", "voice", "media")],
    "signup_rejected": [(g, "rate_limited") for g in (signups._guard, signups._confirm_guard, signups._resend_guard,
                                                      signups._agency_guard)],
    "agency_application_rejected": [(agency._guard, "rate_limited")],
}
CASES = [(guard, event, reason, FRONT, 429) for event, guards in GUARDS.items() for guard, reason in guards] + [
    (guards[0][0], event, "bad_origin", origin, 403) for event, guards in GUARDS.items()
    for origin in (None, "https://evil.invalid")]


@pytest.mark.parametrize(("guard", "event", "reason", "origin", "status"), CASES)
async def test_each_named_refusal_is_bounded_and_keeps_its_answer(caplog, guard, event, reason, origin, status):
    limiter, answers = Full(), set()
    for _ in range(1000):
        with pytest.raises(ApiError) as exc:
            await guard(request(limiter, origin))
        answers.add((exc.value.status, exc.value.error, exc.value.reason))
    assert len(answers) == 1 and answers.pop()[0] == status  # the same answer, logged or not
    assert lines(caplog) == [(event, reason, IP, None)] * LINES + [(event, reason, None, n) for n in (1, 10, 100)]
    assert limiter.calls == (0 if status == 403 else 1000)  # the bound itself never asks the database


async def test_the_daily_upload_limit_is_bounded_too(caplog):
    service = upload_service(Full())
    for _ in range(50):
        with pytest.raises(ApiError) as exc:
            await service.issue_grant("creator-a", "voice", IP)
        assert (exc.value.status, exc.value.reason) == (429, "upload_rate_limited")
    assert lines(caplog)[:LINES] == [("upload_rejected", "voice_daily_limit", IP, None)] * LINES
    assert [n for *_, n in lines(caplog)[LINES:]] == [1, 10]


@pytest.mark.parametrize("action", ["status", "confirm", "attempt"])
@pytest.mark.parametrize(("token", "reason"), [("0" * 64, "bad_status_token"), (None, "no_status_token")])
async def test_a_wrong_status_token_is_bounded_and_keeps_its_answer(caplog, action, token, reason):
    class Repo:
        async def by_order_id(self, order_id):
            return {"status_token_hash": "f" * 64} if order_id == "order_known" else None

    service = payment_service(None)
    service.repo = Repo()
    more = {"status": (IP,), "confirm": (None, IP), "attempt": ("razorpay", IP)}[action]
    answers = set()
    for order_id in ["order_known"] * 1000 + ["order_other"]:  # an order that does not exist writes no line, as before
        with pytest.raises(ApiError) as exc:
            await getattr(service, action)(order_id, token, *more)
        answers.add((exc.value.status, exc.value.error, exc.value.reason))
    assert len(answers) == 1 and answers.pop()[0] == 404
    event = "payment_status_rejected"
    assert lines(caplog) == [(event, reason, IP, None)] * LINES + [(event, reason, None, n) for n in (1, 10, 100)]
    orders = [getattr(r, "order_id", None) for r in caplog.records if hasattr(r, "security_event")]
    assert orders == ["order_known"] * LINES + [None] * 3


def test_a_noisy_source_hides_neither_another_source_nor_another_reason(caplog):
    for _ in range(5000):
        anonymous_refusal("signup_rejected", "bad_origin", IP)
    caplog.clear()
    anonymous_refusal("signup_rejected", "bad_origin", "198.51.100.7")
    anonymous_refusal("signup_rejected", "rate_limited", IP)
    anonymous_refusal("payment_rejected", "bad_origin", IP)
    assert lines(caplog) == [("signup_rejected", "bad_origin", "198.51.100.7", None),
                             ("signup_rejected", "rate_limited", IP, None),
                             ("payment_rejected", "bad_origin", IP, None)]


def test_many_sources_use_a_fixed_amount_of_memory_and_lines(caplog):
    for n in range(20_000):
        anonymous_refusal("upload_rejected", "bad_origin", f"10.0.{n // 256}.{n % 256}")
    [hour] = refusals._hours.values()
    assert len(hour.logged) == SOURCES
    assert hour.suppressed == 20_000 - SOURCES  # later sources are not shown, but counted
    assert [n for *_, n in lines(caplog) if n] == [1, 10, 100, 1000, 10_000]
    for _ in range(LINES):  # a source already in the table still gets its own lines
        anonymous_refusal("upload_rejected", "bad_origin", "10.0.0.0")
    assert sum(ip == "10.0.0.0" for _, _, ip, _ in lines(caplog)) == LINES


def test_a_new_hour_reports_the_exact_total_and_starts_again(caplog, clock):
    for _ in range(LINES + 37):
        anonymous_refusal("signup_rejected", "bad_origin", IP)
    caplog.clear()
    clock.now += WINDOW_SECONDS - 1
    anonymous_refusal("signup_rejected", "bad_origin", IP)
    assert lines(caplog) == []
    clock.now += 1
    anonymous_refusal("signup_rejected", "bad_origin", IP)
    assert lines(caplog) == [("signup_rejected", "bad_origin", None, 38), ("signup_rejected", "bad_origin", IP, None)]


def test_a_new_hour_reports_no_total_when_none_is_missing(caplog, clock):
    for _ in range(LINES + 1):
        anonymous_refusal("signup_rejected", "bad_origin", IP)
    caplog.clear()
    clock.now += WINDOW_SECONDS
    anonymous_refusal("signup_rejected", "bad_origin", IP)
    assert lines(caplog) == [("signup_rejected", "bad_origin", IP, None)]  # the count of 1 was already logged


def test_only_the_named_refusals_are_bounded():
    """No other event, and above all no recovery event, may ever be suppressed."""
    def calls(name):
        return [(p.relative_to(APP).as_posix(), c) for p in sorted(APP.rglob("*.py"))
                for c in ast.walk(ast.parse(p.read_text(encoding="utf-8")))
                if isinstance(c, ast.Call) and getattr(c.func, "id", getattr(c.func, "attr", None)) == name]

    anonymous = [(where, c.args[0].value) for where, c in calls("anonymous_refusal")]
    # 13 calls: 9 guards, a wrong payment status token, request_limited (P-12), and SR-C1-2's two: a token refused by
    # app.obs.gate, and every other refusal of the OBS and realtime routes, which anybody can cause without end
    assert len(anonymous) == 13 and {event for _, event in anonymous} == GUARDS.keys() | {
        "payment_status_rejected", "request_limited", "obs_request_refused", "request_rejected"}
    assert [where for where, event in anonymous if event in ("obs_request_refused", "request_rejected")] == [
        "security/dependencies.py", "security/request_limits.py"]
    assert [where for where, event in anonymous if event == "payment_status_rejected"] == ["payments/service.py"]
    assert [where for where, event in anonymous if event == "request_limited"] == ["security/request_limits.py"]  # P-12
    # the only ways into the bound: the anonymous refusals above, and refused creator image uploads
    assert [(where, ast.unparse(c.args[0])) for where, c in calls("_bounded")] == [
        ("security/refusals.py", "event"), ("security/refusals.py", "'creator_image_rejected'")]
    assert [where for where, _ in calls("creator_image_refusal")] == ["onboarding/images.py",
                                                                      "routers/creator_images.py"]
    assert not (GUARDS.keys() | {"creator_image_rejected", "payment_status_rejected", "request_limited",
                               "obs_request_refused", "request_rejected"}) & RECOVERY.keys()
