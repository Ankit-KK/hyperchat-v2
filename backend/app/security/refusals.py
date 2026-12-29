"""Security events for refusals that can be triggered without end, bounded in process memory. Only for:
  - anonymous_refusal (Q-63): an origin refusal or a rate limit on the payment, viewer upload, signup and agency
    application routes. The source is the client address;
    Also a request over the limits of app.security.request_limits (P-12), and a missing or wrong payment status token
    (payment_status_rejected; its lines for a source name the order too);
  - creator_image_refusal: a refused creator image upload. The source is the creator.
Never a database call: no other limit covers these refusals, so a write for each would make an attack cheaper.

Per event and reason, in each hour:
  - the first LINES refusals of each source are logged as before, for at most SOURCES addresses or CREATORS creators;
  - every other refusal is only counted. The count so far is logged at 1, 10, 100, ... as the same event and reason with
    `count` and no source, and the exact total once the next refusal of that event and reason opens a new hour.
shortcut: each API worker process counts for itself, so the real maximum is this times the workers; share the count
when that is too much.
"""

import time
from dataclasses import dataclass, field

from app.security.audit import security_event

LINES, SOURCES, CREATORS, WINDOW_SECONDS = 5, 100, 1000, 3600


@dataclass
class _Hour:
    started: float
    logged: dict[str | None, int] = field(default_factory=dict)  # source -> lines; at most the caller's limit
    suppressed: int = 0
    reported: int = 0


_hours: dict[tuple[str, str], _Hour] = {}  # (event, reason): fixed codes only, so this cannot grow with requests


def anonymous_refusal(event: str, reason: str, client_ip: str | None, *, order_id: str | None = None) -> None:
    _bounded(event, reason, SOURCES, client_ip, client_ip=client_ip, order_id=order_id)


def creator_image_refusal(reason: str, streamer_id: str) -> None:
    _bounded("creator_image_rejected", reason, CREATORS, streamer_id, streamer_id=streamer_id)


def _bounded(event: str, reason: str, sources: int, source: str | None, **shown: str | None) -> None:
    now = time.monotonic()
    hour = _hours.get((event, reason))
    if hour is None or now - hour.started >= WINDOW_SECONDS:
        if hour is not None and hour.suppressed > hour.reported:
            security_event(event, reason=reason, count=hour.suppressed)
        hour = _hours[event, reason] = _Hour(now)
    lines = hour.logged.get(source, 0)
    if lines < LINES and (lines or len(hour.logged) < sources):
        hour.logged[source] = lines + 1
        security_event(event, reason=reason, **shown)
        return
    hour.suppressed += 1
    if hour.suppressed == max(1, hour.reported * 10):
        hour.reported = hour.suppressed
        security_event(event, reason=reason, count=hour.suppressed)
