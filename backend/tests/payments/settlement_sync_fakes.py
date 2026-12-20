"""A fake provider for the settlement sync tests (A5, migration 0099): serves the synthetic JSON pages in
settlement_sync_fixtures/ and records every request, so a test can assert that only GETs to read-only paths were sent.
Nothing here opens a socket: httpx.MockTransport answers in-process."""

import json
from pathlib import Path

import httpx

FIXTURES = Path(__file__).with_name("settlement_sync_fixtures")


def load(provider: str) -> dict:
    return json.loads((FIXTURES / f"{provider}.json").read_text(encoding="utf-8"))


class FakeProvider:
    """`fail` maps a route key to a list of HTTP statuses answered (in order) before the real page."""

    def __init__(self, provider: str, data: dict | None = None, fail: dict | None = None) -> None:
        self.provider, self.data = provider, data or load(provider)
        self.fail = {k: list(v) for k, v in (fail or {}).items()}
        self.requests: list[tuple[str, str, dict]] = []
        self.transport = httpx.MockTransport(self._handle)

    def _pages(self, key: str) -> list:
        return self.data.get(key, [{"entity": "collection", "count": 0, "items": []}
                                   if self.provider == "razorpay" else {"object": "list", "has_more": False, "data": []}])

    def _handle(self, request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params.multi_items())
        self.requests.append((request.method, request.url.path, params))
        path = request.url.path
        if self.provider == "razorpay":
            if path == "/v1/settlements":
                key = "settlements"
            else:
                key = f"recon:{params['year']}-{params['month']}-{params['day']}"
            page = int(params.get("skip", 0)) // int(params["count"])
        else:
            key = "payouts" if path == "/v1/payouts" else f"balance_transactions:{params['payout']}"
            page, after = 0, params.get("starting_after")
            if after:
                page = next(i + 1 for i, p in enumerate(self._pages(key)) if p["data"][-1]["id"] == after)
        if self.fail.get(key):
            status = self.fail[key].pop(0)
            return httpx.Response(status, headers={"Retry-After": "2"} if status == 429 else {}, json={"error": "x"})
        pages = self._pages(key)
        body = pages[page] if page < len(pages) else pages[-1] | ({"items": []} if self.provider == "razorpay" else {})
        return httpx.Response(200, json=body)


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
