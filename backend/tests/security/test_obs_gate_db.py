"""SR-C1-2: app.obs.gate with PostgreSQL (test_obs_gate.py and test_obs_gate_limits.py have the gate itself)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from app.obs.gate import ObsGate
from app.security.crypto import sha256_hex
from app.security.pg_stores import PostgresObsTokenStore
from tests.integration import fixture_db, make_streamer, requires_db
from tests.jobs.test_jobs_db import factory
from tests.realtime.test_realtime_db import auth, obs_token, own, rt  # noqa: F401 (rt: a fixture)
from tests.security.test_obs_gate import app_gate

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


@pytest.mark.parametrize("change", ["revoked_at = now()", "expires_at = now()", "is_active = false", "home = '1/1'"],
                         ids=["revoked", "expired", "inactive", "restored"])
def test_postgresql_refuses_a_link_the_list_still_has_and_the_list_drops_it(rt, change):  # noqa: F811
    """The database has the last word, on every route, whatever the list says (home: as after a restore, 0121)."""
    token = obs_token(make_streamer("authtest-obsgate-last"))
    digest, hdr = bytes.fromhex(sha256_hex(token)), {"x-obs-token": token}
    channel = own("private-authtest-obsgate-last-audio", token)
    assert rt.get("/api/v1/obs/session", headers=hdr).status_code == 200
    assert auth(rt, channel, hdr).status_code == 200
    gate = app_gate(rt.app)
    with fixture_db() as conn:
        assert conn.execute(f"UPDATE public.obs_tokens SET {change} WHERE token_hash = %s",
                            (sha256_hex(token),)).rowcount == 1
    for request in (lambda: rt.get("/api/v1/obs/session", headers=hdr), lambda: auth(rt, channel, hdr)):
        gate.known.add(digest)
        assert request().status_code == 401
        assert digest not in gate.known


def test_simultaneous_requests_of_one_link_up_to_its_limits_are_all_served(rt):  # noqa: F811
    """The real counters and connections: 30 sessions, 60 overlay reads and 30 channel sign-ins, eight at a time."""
    token = obs_token(make_streamer("authtest-obsgate-busy"))
    hdr, channel = {"x-obs-token": token}, own("private-authtest-obsgate-busy-audio", token)
    requests = [*[lambda: rt.get("/api/v1/obs/session", headers=hdr)] * 30,
                *[lambda: rt.get("/api/v1/obs/overlay-config", headers=hdr)] * 60, *[lambda: auth(rt, channel, hdr)] * 30]
    with ThreadPoolExecutor(8) as pool:
        got = [r.status_code for r in pool.map(lambda request: request(), requests)]
    assert got == [200] * 120
