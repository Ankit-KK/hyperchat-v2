"""SR-C1-2: the real token store behind app.obs.gate (test_obs_gate.py has the gate itself)."""

import asyncio
from datetime import UTC, datetime, timedelta

from app.obs.gate import ObsGate
from app.security.crypto import sha256_hex
from app.security.pg_stores import PostgresObsTokenStore
from tests.integration import fixture_db, make_streamer, requires_db
from tests.jobs.test_jobs_db import factory
from tests.realtime.test_realtime_db import obs_token

pytestmark = requires_db
NOW = datetime.now(UTC)
STATES = {  # name -> the columns of a token, and whether validate() accepts it
    "new": ({}, True), "revoking": ({"revoked_at": NOW + timedelta(hours=1)}, True),
    "expires later": ({"expires_at": NOW + timedelta(hours=1)}, True), "revoked": ({"revoked_at": NOW}, False),
    "inactive": ({"is_active": False}, False), "expired": ({"expires_at": NOW - timedelta(minutes=1)}, False),
}


def test_the_list_holds_exactly_what_the_check_accepts_and_reading_it_records_nothing():
    sid = make_streamer("authtest-obsgate-states")
    tokens = {name: obs_token(sid, **columns) for name, (columns, _) in STATES.items()}
    elsewhere = obs_token(sid)  # from a restored backup (0121)
    with fixture_db() as conn:
        conn.execute("UPDATE public.obs_tokens SET home = 'another-database' WHERE token_hash = %s",
                     (sha256_hex(elsewhere),))
        conn.execute("INSERT INTO public.obs_tokens (streamer_id, token_hash, is_active) VALUES (%s, 'not-a-hash', true)",
                     (sid,))
    tokens["elsewhere"] = elsewhere
    store = PostgresObsTokenStore(factory())
    listed = set(asyncio.run(store.usable_hashes(100_000)))
    assert "not-a-hash" not in listed
    with fixture_db() as conn:
        used = conn.execute("SELECT count(*) FROM public.obs_tokens WHERE streamer_id = %s AND last_used_at IS NOT NULL",
                            (sid,)).fetchone()[0]
    assert used == 0
    accepted = {name for name, t in tokens.items() if asyncio.run(store.validate(sha256_hex(t)))}
    assert accepted == {name for name, t in tokens.items() if sha256_hex(t) in listed} == {
        name for name, (_, ok) in STATES.items() if ok}
    assert len(asyncio.run(store.usable_hashes(2))) == 2


def test_the_gate_with_postgresql_a_new_link_passes_and_an_invented_one_does_not():
    token, invented = obs_token(make_streamer("authtest-obsgate-pass")), "obs_" + "0" * 64

    async def both():
        gate = ObsGate(PostgresObsTokenStore(factory()))
        return await asyncio.gather(gate.refusal(token, "203.0.113.1"), gate.refusal(invented, "203.0.113.1"))
    assert asyncio.run(both()) == [None, (401, "invalid_token", None)]
