"""Migration 0050 (owner 2026-11-29) and 0065 (F-1, owner F1-1): the ECB's daily rates through Frankfurter. The fetch is always mocked (an httpx
MockTransport); the database steps of the loop are replaced by in-memory fakes (test_exchange_rates_db runs them)."""

import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from app.alerts import KINDS
from app.public import exchange_rates as fx
from app.public.exchange_rates import BUILT_IN, Rates, Rejected

NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)
# the live answer of 2026-11-29 (a Sunday: the Friday's ECB publication)
LIVE = [{"date": "2026-11-27", "base": "EUR", "quote": "AUD", "rate": 1.6431},
        {"date": "2026-11-27", "base": "EUR", "quote": "CAD", "rate": 1.5608},
        {"date": "2026-11-27", "base": "EUR", "quote": "GBP", "rate": 0.83504},
        {"date": "2026-11-27", "base": "EUR", "quote": "INR", "rate": 101.904},
        {"date": "2026-11-27", "base": "EUR", "quote": "PHP", "rate": 69.828},
        {"date": "2026-11-27", "base": "EUR", "quote": "USD", "rate": 1.0957}]


def decoded(payload=LIVE):
    return json.loads(json.dumps(payload), parse_float=Decimal)


def test_the_live_answer_gives_inr_per_unit_of_every_supported_currency_at_6_decimals():
    day, rates = fx.parse(decoded())
    assert day == date(2026, 11, 27)
    assert set(rates) == set(fx.STORED)  # INR itself is 1 and not stored
    assert rates["EUR"] == Decimal("101.904000")
    assert rates["USD"] == (Decimal("101.904") / Decimal("1.0957")).quantize(Decimal("0.000001"))
    assert rates["PHP"] == Decimal("1.459357")  # 101.904 / 69.828 = 1.4593572...
    assert all(v.as_tuple().exponent == -6 for v in rates.values())


def test_aed_is_derived_from_usd_at_the_fixed_peg():
    _, rates = fx.parse(decoded())
    usd = Decimal("101.904") / Decimal("1.0957")
    assert rates["AED"] == (usd / Decimal("3.6725")).quantize(Decimal("0.000001"))
    assert fx.AED_PER_USD == Decimal("3.6725")


@pytest.mark.parametrize("payload, code", [
    (LIVE[:-1], "bad_shape"),                                                   # a quote missing
    (LIVE + [dict(LIVE[0], quote="JPY")], "bad_shape"),                         # one too many
    ([dict(LIVE[0], quote="USD")] + LIVE[1:], "bad_shape"),                     # USD twice, AUD missing
    ([dict(LIVE[0], base="USD")] + LIVE[1:], "bad_shape"),                      # another base
    ([dict(LIVE[0], date="2026-11-26")] + LIVE[1:], "bad_shape"),               # two publication days
    ([dict(LIVE[0], rate=0)] + LIVE[1:], "bad_rate"),
    ([dict(LIVE[0], rate=-1.6)] + LIVE[1:], "bad_rate"),
    ([dict(LIVE[0], rate="1.6")] + LIVE[1:], "bad_rate"),
    ([dict(LIVE[0], rate=True)] + LIVE[1:], "bad_rate"),
    ([dict(r, date="27/11/2026") for r in LIVE], "bad_date"),
    ({"rates": {}}, "bad_shape"),                                               # the v1 shape
    ([dict(LIVE[0], quote=["AUD"])] + LIVE[1:], "bad_shape"),                    # not strings
    ([dict(LIVE[0], date=None)] + LIVE[1:], "bad_shape"),
])
def test_an_answer_that_is_not_exactly_the_six_ecb_quotes_is_refused(payload, code):
    with pytest.raises(Rejected, match=f"^{code}$"):
        fx.parse(decoded(payload))


def _migration_0065():
    import importlib.util
    from pathlib import Path
    (path,) = (Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions").glob("0065_*.py")
    spec = importlib.util.spec_from_file_location("_m0065_units", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_bounds_are_the_approved_constants_and_equal_the_databases():
    """F1-1 (owner 2026-12-03): 10 % against the newest version, 15 % against the 7-day reference, an alert from 5 %;
    the fetcher's mirrors equal migration 0065's (the database alone enforces them)."""
    m = _migration_0065()
    assert (fx.MAX_MOVE, fx.MAX_MOVE_ANCHOR) == (Decimal(m.MAX_MOVE_ROW), Decimal(m.MAX_MOVE_ANCHOR)) == (
        Decimal("0.10"), Decimal("0.15"))
    assert m.ALERT_MOVE == "0.05" and fx.ANCHOR_AGE == timedelta(days=m.ANCHOR_DAYS) == timedelta(days=7)
    assert fx.MAX_AGE == timedelta(days=m.DATE_WINDOW_DAYS) and fx.STALE_AFTER == timedelta(days=m.STALE_DAYS)


def test_the_built_in_table_covers_every_supported_currency_and_inr_is_one():
    assert set(BUILT_IN.to_inr) == set(fx.STORED) | {"INR"} and BUILT_IN.to_inr["INR"] == 1 and BUILT_IN.id is None


def test_the_protected_alert_kinds_are_registered_and_only_the_database_writes_them():
    from app.alerts import DB_ONLY_KINDS, RECORDED_KINDS
    protected = set(_migration_0065().KINDS)
    assert protected == {"exchange_rates_recorded_move", "exchange_rates_refused", "exchange_rates_not_current",
                         "exchange_rates_fetch_failing", "exchange_rates_owner_override"}
    assert protected <= set(KINDS) and protected <= set(DB_ONLY_KINDS) and not protected & set(RECORDED_KINDS)


def test_the_source_is_pinned_to_the_ecb_through_the_approved_endpoint():
    """Requirement 3: one constant URL and query (ECB only, no blended providers); no setting or environment variable
    can point the fetch elsewhere, and redirects are never followed (test_a_redirect_is_never_followed)."""
    from app.core.config import Settings
    assert (fx.URL, fx.PARAMS) == ("https://api.frankfurter.dev/v2/rates",
                                   {"base": "EUR", "quotes": "INR,USD,GBP,AUD,CAD,PHP", "providers": "ecb"})
    rates_fields = [f for f in Settings.model_fields if f.startswith(("exchange", "rates_", "fx_", "frankfurter"))]
    assert sorted(rates_fields) == ["exchange_rates_enabled", "exchange_rates_poll_seconds"]


# ── the pass, with the database replaced ─────────────────────────────────────────────────────────────────────

class Updater(fx.RatesUpdater):
    def __init__(self, handler, newest: Rates, now: datetime = NOW, recorded_id=42) -> None:
        self.requests: list[httpx.Request] = []

        def transport(request):
            self.requests.append(request)
            return handler(request)
        super().__init__(None, httpx.AsyncClient(transport=httpx.MockTransport(transport)), clock=lambda: now)
        self.newest, self.recorded, self.reported, self.recorded_id = newest, [], [], recorded_id

    async def _newest(self):
        return self.newest

    async def _record(self, day, rates):
        self.recorded.append((day, rates))
        return self.recorded_id

    async def _report_failure(self, code):
        self.reported.append(code)


def ok(request):
    return httpx.Response(200, json=LIVE)


def stored(age: timedelta, confirmed: timedelta | None = None) -> Rates:
    _, rates = fx.parse(decoded())
    return Rates({"INR": Decimal(1), **rates}, id=7, rate_date=date(2026, 11, 26), fetched_at=NOW - age,
                 confirmed_at=NOW - (age if confirmed is None else confirmed))


def test_a_due_fetch_asks_frankfurter_v2_for_the_ecb_only_and_records_the_rates():
    u = Updater(ok, stored(timedelta(hours=25)))
    assert asyncio.run(u.run_once()) == "recorded"
    [request] = u.requests
    assert (request.url.scheme, request.url.host, request.url.path) == ("https", "api.frankfurter.dev", "/v2/rates")
    assert dict(request.url.params) == {"base": "EUR", "quotes": "INR,USD,GBP,AUD,CAD,PHP", "providers": "ecb"}
    [(day, rates)] = u.recorded
    assert day == date(2026, 11, 27) and set(rates) == set(fx.STORED)
    assert u.reported == []


def test_a_fetch_is_due_once_a_day_by_the_newest_versions_last_confirmed_fetch():
    """Requirement 1: publication date versus fetch time. A version published days ago but confirmed an hour ago (a
    weekend or holiday republication) is current: not due, and not stale."""
    assert asyncio.run(Updater(ok, stored(timedelta(hours=23))).run_once()) == "not_due"
    u = Updater(ok, stored(timedelta(days=4), confirmed=timedelta(hours=1)))
    assert asyncio.run(u.run_once()) == "not_due" and u.requests == []
    assert asyncio.run(Updater(ok, BUILT_IN).run_once()) == "recorded"  # no version yet: due at once


def test_a_republication_is_no_new_version_and_no_alarm():
    """Requirement 1: the database answers the newest version's own id for the same publication date and rates."""
    u = Updater(ok, stored(timedelta(hours=25)), recorded_id=7)
    assert asyncio.run(u.run_once()) == "republished" and u.reported == []


def test_a_refusal_by_the_database_keeps_the_last_good_rates_and_is_reported():
    """Requirement 5: the database refused (and alerted) a move, a date or an empty table; the pass reports it so the
    database also counts repeated failures."""
    u = Updater(ok, stored(timedelta(hours=25)), recorded_id=None)
    assert asyncio.run(u.run_once()) == "refused_by_database" and u.reported == ["refused_by_database"]


@pytest.mark.parametrize("day", ["2026-11-21", "2026-11-30"])  # 8 days old, or tomorrow
def test_an_answer_for_a_day_not_current_is_refused_and_reported(day):
    u = Updater(lambda r: httpx.Response(200, json=[dict(x, date=day) for x in LIVE]), stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "old_date" and u.recorded == [] and u.reported == ["old_date"]


def test_a_redirect_is_never_followed():
    u = Updater(lambda r: httpx.Response(301, headers={"Location": "https://api.frankfurter.dev/v1/latest"}),
                stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "http_301"
    assert len(u.requests) == 1 and u.recorded == [] and u.reported == ["http_301"]


def test_a_network_failure_is_unavailable_reported_and_never_raises():
    def down(request):
        raise httpx.ConnectError("down", request=request)
    u = Updater(down, BUILT_IN)
    assert asyncio.run(u.run_once()) == "unavailable" and u.reported == ["unavailable"]


# ── run-6 hardening: capped, deadline-bound reads; no NaN / Infinity / Overflow ────────────────────────────────

def test_an_answer_past_the_size_cap_is_refused_without_reading_it_all():
    sent = []

    async def endless():
        for _ in range(1000):  # 1000 x 1 KiB, far past the 64 KiB cap
            sent.append(1)
            yield b" " * 1024
    u = Updater(lambda r: httpx.Response(200, content=endless()), stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "too_large" and u.recorded == []
    assert len(sent) <= fx.MAX_RESPONSE_BYTES // 1024 + 2  # stopped at the cap
    assert u.reported == ["too_large"]


def test_a_trickling_answer_ends_at_the_overall_deadline(monkeypatch):
    monkeypatch.setattr(fx, "DEADLINE_SECONDS", 0.2)

    async def trickle():
        while True:  # every byte inside any per-phase timeout, the whole answer never
            await asyncio.sleep(0.05)
            yield b" "
    u = Updater(lambda r: httpx.Response(200, content=trickle()), stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "unavailable" and u.recorded == []


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_nan_and_infinity_in_the_answer_are_refused(constant):
    body = json.dumps(LIVE).replace("101.904", constant)
    u = Updater(lambda r: httpx.Response(200, content=body.encode()), stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "bad_json" and u.recorded == []


def test_a_decimal_overflow_is_a_refused_rate_not_an_unalerted_crash():
    payload = [dict(r, rate=Decimal("1E+999999") if r["quote"] == "INR" else
                    Decimal("1E-999999") if r["quote"] == "USD" else Decimal(str(r["rate"]))) for r in LIVE]
    with pytest.raises(Rejected, match="bad_rate"):
        fx.parse(payload)


def test_no_nan_or_infinity_ever_reaches_the_database(monkeypatch):
    day, rates = fx.parse(decoded())
    monkeypatch.setattr(fx, "parse", lambda payload: (day, {**rates, "GBP": Decimal("NaN")}))
    u = Updater(ok, stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "bad_rate" and u.recorded == [] and u.reported == ["bad_rate"]


def test_the_worker_clients_ignore_proxy_settings_and_bound_every_phase(monkeypatch):
    from app.core.config import Settings
    from app.worker import build_revalidator
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    settings = Settings(exchange_rates_enabled=True, frontend_revalidate_url="https://hyperchat.space/api/revalidate",
                        frontend_revalidate_secret="s" * 40)
    for client in (fx.build_client(), build_revalidator(settings, None).client):
        assert client.trust_env is False
        t = client.timeout
        assert None not in (t.connect, t.read, t.write, t.pool)


def test_the_rates_unit_refuses_any_role_but_its_own_and_does_nothing_while_disabled(capsys):
    """Migration 0065 (F-1): python -m app.public.exchange_rates runs only as hyperchat_rates (never the API's
    credential, which can no longer record), and does nothing while HYPERCHAT_EXCHANGE_RATES_ENABLED is off."""
    from app.core.config import Settings
    assert asyncio.run(fx.run_cli(Settings(exchange_rates_enabled=True))) == 2  # db_user hyperchat_app
    assert "HYPERCHAT_DB_USER must be hyperchat_rates" in capsys.readouterr().err
    assert asyncio.run(fx.run_cli(Settings(db_user="hyperchat_rates", exchange_rates_enabled=False))) == 0
    assert "disabled" in capsys.readouterr().out
