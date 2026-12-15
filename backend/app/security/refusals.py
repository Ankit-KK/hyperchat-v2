"""Security events for refusals anyone can trigger without signing in (Q-63), bounded in process memory.

Only for an origin refusal or a rate limit on the payment, viewer upload, signup and agency application routes. Never a
database call: these refusals come before any other limit, so a write for each would make an attack cheaper.

Per event and reason, in each hour:
  - the first LINES refusals of each client address are logged as before, for at most SOURCES addresses;
  - every other refusal is only counted. The count so far is logged at 1, 10, 100, ... as the same event and reason with
    `count` and no client_ip, and the exact total once the next refusal of that event and reason opens a new hour.
shortcut: each API worker process counts for itself, so the real maximum is this times the workers; share the count
when that is too much.
"""

import time
from dataclasses import dataclass, field

from app.security.audit import security_event

LINES, SOURCES, WINDOW_SECONDS = 5, 100, 3600


@dataclass
class _Hour:
    started: float
    logged: dict[str | None, int] = field(default_factory=dict)  # client address -> lines; at most SOURCES entries
    suppressed: int = 0
    reported: int = 0


_hours: dict[tuple[str, str], _Hour] = {}  # (event, reason): fixed codes only, so this cannot grow with requests


def anonymous_refusal(event: str, reason: str, client_ip: str | None) -> None:
    now = time.monotonic()
    hour = _hours.get((event, reason))
    if hour is None or now - hour.started >= WINDOW_SECONDS:
        if hour is not None and hour.suppressed > hour.reported:
            security_event(event, reason=reason, count=hour.suppressed)
        hour = _hours[event, reason] = _Hour(now)
    lines = hour.logged.get(client_ip, 0)
    if lines < LINES and (lines or len(hour.logged) < SOURCES):
        hour.logged[client_ip] = lines + 1
        security_event(event, reason=reason, client_ip=client_ip)
        return
    hour.suppressed += 1
    if hour.suppressed == max(1, hour.reported * 10):
        hour.reported = hour.suppressed
        security_event(event, reason=reason, count=hour.suppressed)
