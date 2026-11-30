"""The production checkout readiness gate (owner register test 41, SEC-03; test 45, SEC-06).

Production checkout opens only while payment_launch_readiness() (migration 0054) reports ready: every 0054 object in
place, no runtime write right restored, and a successful SEC-06 monitor run in the last 15 minutes. Fail closed: a
missing function (0054 not applied), an error or any other answer is "not ready". Only checkout consults it;
moderation, OBS and the dashboard never do.
"""

import logging

log = logging.getLogger("hyperchat.payments")


async def checkout_readiness(connection_factory) -> tuple[bool, list[str]]:
    """(ready, problems). Never raises."""
    try:
        async with connection_factory() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.payment_launch_readiness()")
            answer = (await cur.fetchone())[0]
    except Exception as exc:  # noqa: BLE001 - 0054 missing, a lost connection: not ready
        log.warning("checkout readiness unavailable", extra={"error": type(exc).__name__})
        return False, ["readiness_unavailable"]
    if not isinstance(answer, dict) or not isinstance(answer.get("problems"), list):
        return False, ["readiness_malformed"]
    problems = [str(p) for p in answer["problems"]]
    return answer.get("ready") is True and not problems, problems
