"""Token buckets in process memory (app.security.request_limits, app.obs.gate)."""

import time
from collections import OrderedDict

KEYS = 10_000


class Buckets:
    """Token buckets per key, least recently used dropped first."""

    def __init__(self, rate: float, burst: int, size: int = KEYS) -> None:
        self.rate, self.burst, self.size = rate, burst, size
        self._keys: OrderedDict[str, tuple[float, float]] = OrderedDict()

    def take(self, key: str) -> float:
        """0 when the request fits; otherwise the seconds until the next one does. A refusal takes nothing."""
        now = time.monotonic()
        tokens, at = self._keys.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - at) * self.rate)
        wait = 0.0 if tokens >= 1 else (1 - tokens) / self.rate
        self._keys[key] = (tokens if wait else tokens - 1, now)
        self._keys.move_to_end(key)
        if len(self._keys) > self.size:
            self._keys.popitem(last=False)
        return wait

    def empty(self, key: str) -> bool:
        """Would take() refuse now? Takes nothing."""
        tokens, at = self._keys.get(key, (self.burst, 0.0))
        return tokens + (time.monotonic() - at) * self.rate < 1

    def give_back(self, key: str) -> None:
        if key in self._keys:
            tokens, at = self._keys[key]
            self._keys[key] = (min(self.burst, tokens + 1), at)
