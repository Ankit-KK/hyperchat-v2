"""SR-C1-2: app.obs.gate with PostgreSQL (test_obs_gate.py and test_obs_gate_limits.py have the gate itself)."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest

from app.obs import service as limits
from app.obs.gate import ObsGate
from app.realtime.auth import RATE_CREDENTIAL
from app.security.crypto import sha256_hex
from app.security.pg_stores import PostgresObsTokenStore
from tests.integration import fixture_db, make_streamer, requires_db
from tests.jobs.test_jobs_db import factory
from tests.realtime.test_realtime_db import auth, obs_token, own, rt  # noqa: F401 (rt: a fixture)
from tests.obs.test_obs_db import BASE, STORE, queued
from tests.security.test_obs_gate import AUTH, SESSION, app_gate, call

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


def test_simultaneous_reads_and_sign_ins_of_one_link_up_to_its_limits_are_all_served(rt):  # noqa: F811
    """The real counters and connections: 30 sessions, 60 overlay reads and 30 channel sign-ins, eight at a time.
    No claims: they are in the next test."""
    token = obs_token(make_streamer("authtest-obsgate-busy"))
    hdr, channel = {"x-obs-token": token}, own("private-authtest-obsgate-busy-audio", token)
    requests = [*[lambda: rt.get("/api/v1/obs/session", headers=hdr)] * 30,
                *[lambda: rt.get("/api/v1/obs/overlay-config", headers=hdr)] * 60, *[lambda: auth(rt, channel, hdr)] * 30]
    with ThreadPoolExecutor(8) as pool:
        got = [r.status_code for r in pool.map(lambda request: request(), requests)]
    assert got == [200] * 120


def test_a_links_full_allowance_of_audio_claims_at_the_same_moment(rt, monkeypatch):  # noqa: F811
    """The owner's condition: simultaneous audio claims are not wrongly throttled. One link, all together: its 120 claims of
    a minute and one more, 30 sessions, 60 overlay reads, 30 channel sign-ins and 30 pictures, with five alerts waiting.

    Really parallel: all 271 requests start in the application's own event loop and pass its real middleware, gate, token
    store and counters. They are in progress together, as in one API process, and share its two OBS connections, so
    PostgreSQL works on at most two at a time and the others wait for a connection. `most` proves the first part, the
    pool's own numbers the second. Not shown here: a second process, nginx and the network (DEV)."""
    sid = make_streamer("authtest-obsgate-claims")
    alerts, token = {queued(sid) for _ in range(5)}, obs_token(sid)
    monkeypatch.setattr(rt.app.state.obs, "public_base", BASE)
    monkeypatch.setattr(rt.app.state.obs, "store", STORE)
    channel, claim = own("private-authtest-obsgate-claims-audio", token), "/api/v1/obs/audio/claim"
    layer = rt.app.middleware_stack
    while not hasattr(layer, "gate"):
        layer = layer.app
    behind, now, most, passed = layer.app, {"all": 0, claim: 0}, {"all": 0, claim: 0}, []
    everybody = asyncio.Event()

    async def counted(scope, receive, send):
        """Behind the gate: a request it refuses never gets here. Everybody waits for the last one, then all go on."""
        kinds = ["all", claim] if scope["path"] == claim else ["all"]
        passed.append(scope["path"])
        for kind in kinds:
            now[kind] += 1
            most[kind] = max(most[kind], now[kind])
        if len(passed) == 271:
            everybody.set()
        try:
            await asyncio.wait_for(everybody.wait(), 30)
            await behind(scope, receive, send)
        finally:
            for kind in kinds:
                now[kind] -= 1
    monkeypatch.setattr(layer, "app", counted)

    def many(rate, **request):
        return [lambda: call(rt.app, token, **request) for _ in range(rate[1])]
    requests = [*many(limits.RATE_CLAIM, path=claim, method="POST"), lambda: call(rt.app, token, path=claim, method="POST"),
                *many(limits.RATE_SESSION, path=SESSION), *many(limits.RATE_OVERLAY, path="/api/v1/obs/overlay-config"),
                *many(RATE_CREDENTIAL, path=AUTH, method="POST", json={"socket_id": "1.2", "channel_name": channel}),
                *many(limits.RATE_PICTURE, path="/api/v1/obs/donations/x/picture", method="POST")]

    async def together():
        return await asyncio.gather(*(request() for request in requests))
    before = rt.app.state.db.stats()["obs"]
    got = rt.portal.call(together)
    after = rt.app.state.db.stats()["obs"]
    claims, others = got[:121], [r.status_code for r in got[121:]]

    assert len(got) == 271 and most == {"all": 271, claim: 121}
    assert after["max"] == 2 and after["waited"] - before["waited"] > 100  # the two connections were really shared
    assert after["timeouts"] == before["timeouts"]  # nobody gave up waiting for one; a deadlock would be a 500 below
    assert others == [200] * 30 + [200] * 60 + [200] * 30 + [404] * 30  # 404: an unknown donation has no picture
    # every alert is played exactly once, whoever asked at the same moment
    assert {r.json()["donation_id"] for r in claims if r.status_code == 200} == alerts
    assert sorted(r.status_code for r in claims) == [200] * 5 + [204] * 115 + [429]
    # the one too many: not the gate (it let all 271 pass and refused nothing), but the counter in PostgreSQL
    assert len(passed) == 271 and "obs_request_refused" not in "\n".join(map(str, rt.capture.records))
    with fixture_db() as conn:
        assert conn.execute("SELECT request_count FROM public.rate_limits WHERE ip_address = %s AND endpoint = %s",
                            (f"obs:{sha256_hex(token)[:32]}", limits.RATE_CLAIM[0])).fetchall() == [(121,)]
