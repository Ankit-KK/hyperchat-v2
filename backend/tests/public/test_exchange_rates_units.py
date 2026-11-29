"""Migration 0050 (owner 2026-11-29): the ECB's daily rates through Frankfurter. The fetch is always mocked (an httpx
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


def test_a_move_of_25_percent_or_more_against_the_newest_rates_is_refused():
    _, rates = fx.parse(decoded())
    base = Rates({"INR": Decimal(1), **rates}, id=7)
    fx.check_move(rates, base)
    fx.check_move({**rates, "GBP": rates["GBP"] * Decimal("1.2499")}, base)
    with pytest.raises(Rejected, match="^moved_gbp$"):
        fx.check_move({**rates, "GBP": rates["GBP"] * Decimal("1.25")}, base)
    with pytest.raises(Rejected, match="^moved_php$"):
        fx.check_move({**rates, "PHP": rates["PHP"] * Decimal("0.75")}, base)


def test_todays_live_rates_pass_against_the_built_in_table():
    """The first fetch after the deploy is compared with the built-in table (about 9 % away today)."""
    fx.check_move(fx.parse(decoded())[1], BUILT_IN)


def test_the_built_in_table_covers_every_supported_currency_and_inr_is_one():
    assert set(BUILT_IN.to_inr) == set(fx.STORED) | {"INR"} and BUILT_IN.to_inr["INR"] == 1 and BUILT_IN.id is None


def test_the_alert_kinds_are_registered():
    assert {"exchange_rates_rejected", "exchange_rates_stale"} <= set(KINDS)


# ── the loop, with the database replaced ─────────────────────────────────────────────────────────────────────

class FakeAlerts:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def record(self, **kwargs):
        self.calls.append(kwargs)
        return "id"


class Updater(fx.RatesUpdater):
    def __init__(self, handler, newest: Rates, now: datetime = NOW) -> None:
        self.requests: list[httpx.Request] = []

        def transport(request):
            self.requests.append(request)
            return handler(request)
        super().__init__(None, FakeAlerts(), httpx.AsyncClient(transport=httpx.MockTransport(transport)),
                         poll_seconds=60, clock=lambda: now)
        self.newest, self.recorded, self.kinds_alerted = newest, [], set()

    async def _newest(self):
        return self.newest

    async def _alerted_since(self, kind, since):
        return kind in self.kinds_alerted

    async def _record(self, day, rates):
        self.recorded.append((day, rates))
        return 42

    async def _alert_once(self, kind, code, newest):
        await super()._alert_once(kind, code, newest)
        self.kinds_alerted.add(kind)


def ok(request):
    return httpx.Response(200, json=LIVE)


def stored(age: timedelta) -> Rates:
    _, rates = fx.parse(decoded())
    return Rates({"INR": Decimal(1), **rates}, id=7, rate_date=date(2026, 11, 26), fetched_at=NOW - age)


def test_a_due_fetch_asks_frankfurter_v2_for_the_ecb_only_and_records_the_rates():
    u = Updater(ok, stored(timedelta(hours=25)))
    assert asyncio.run(u.run_once()) == "recorded"
    [request] = u.requests
    assert (request.url.scheme, request.url.host, request.url.path) == ("https", "api.frankfurter.dev", "/v2/rates")
    assert dict(request.url.params) == {"base": "EUR", "quotes": "INR,USD,GBP,AUD,CAD,PHP", "providers": "ecb"}
    [(day, rates)] = u.recorded
    assert day == date(2026, 11, 27) and set(rates) == set(fx.STORED)
    assert u.alerts.calls == []


def test_a_fetch_is_due_once_a_day_by_the_newest_rows_fetch_time():
    u = Updater(ok, stored(timedelta(hours=23)))
    assert asyncio.run(u.run_once()) == "not_due" and u.requests == []
    assert asyncio.run(Updater(ok, BUILT_IN).run_once()) == "recorded"  # no row yet: due at once


@pytest.mark.parametrize("day", ["2026-11-21", "2026-11-30"])  # 8 days old, or tomorrow
def test_an_answer_for_a_day_not_current_is_refused_and_alerted(day):
    u = Updater(lambda r: httpx.Response(200, json=[dict(x, date=day) for x in LIVE]), stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "old_date" and u.recorded == []
    assert [(c["kind"], c["code"]) for c in u.alerts.calls] == [("exchange_rates_rejected", "old_date")]


def test_a_redirect_is_never_followed():
    u = Updater(lambda r: httpx.Response(301, headers={"Location": "https://api.frankfurter.dev/v1/latest"}),
                stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "http_301"
    assert len(u.requests) == 1 and u.recorded == [] and u.alerts.calls == []  # not stale yet: no alert


def test_a_25_percent_move_keeps_the_last_good_rates_and_alerts_once():
    moved = [dict(r, rate=r["rate"] * 1.3) if r["quote"] == "USD" else r for r in LIVE]  # USD per EUR +30 %
    moved = [dict(r, rate=r["rate"] * 1.4) if r["quote"] == "INR" else r for r in moved]  # INR per EUR +40 %: USD +8 %
    u = Updater(lambda r: httpx.Response(200, json=moved), stored(timedelta(days=1, hours=1)))
    assert asyncio.run(u.run_once()) == "moved_eur" and u.recorded == []
    assert [(c["kind"], c["code"]) for c in u.alerts.calls] == [("exchange_rates_rejected", "moved_eur")]
    assert u.alerts.calls[0]["rate_id"] == "7" and u.alerts.calls[0]["rate_date"] == "2026-11-26"
    assert asyncio.run(u.run_once()) == "moved_eur" and len(u.alerts.calls) == 1  # once per episode


def test_rates_older_than_3_days_alert_stale_once_while_donations_keep_the_last_good_rates():
    u = Updater(lambda r: httpx.Response(503), stored(timedelta(days=3, hours=1)))
    assert asyncio.run(u.run_once()) == "http_503"
    assert [(c["kind"], c["code"]) for c in u.alerts.calls] == [("exchange_rates_stale", "http_503")]
    assert asyncio.run(u.run_once()) == "http_503" and len(u.alerts.calls) == 1
    young = Updater(lambda r: httpx.Response(503), stored(timedelta(days=2, hours=23)))
    assert asyncio.run(young.run_once()) == "http_503" and young.alerts.calls == []


def test_a_network_failure_is_unavailable_and_never_raises():
    def down(request):
        raise httpx.ConnectError("down", request=request)
    u = Updater(down, BUILT_IN)
    assert asyncio.run(u.run_once()) == "unavailable"
    assert [c["kind"] for c in u.alerts.calls] == ["exchange_rates_stale"]  # never fetched at all
    assert u.alerts.calls[0]["rate_id"] == "built_in"
