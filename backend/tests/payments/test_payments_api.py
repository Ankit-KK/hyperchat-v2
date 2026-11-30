"""Phase 7 payments API through the real app (create_app, routers, CORS, error handlers) with in-process
fakes for the database-backed parts (creator rows behind the real PublicService, the payment repository,
the rate limiter), R2 (in-memory) and Razorpay (scripted). tests/payments/test_payments_db.py repeats the
flows on PostgreSQL, including the completion transaction, idempotency and concurrency."""

import hashlib
import logging
import re
from collections import Counter
from decimal import Decimal

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.audio import moderation
from app.core.config import Settings
from app.payments.accounts import AccountHealth, PaymentAccounts
from app.payments.repository import Applied
from app.payments.service import PaymentService
from app.public.exchange_rates import BUILT_IN, Rates
from app.public.service import PublicService
from app.soundboard.library import HypersoundLibrary
from app.storage.memory import InMemoryObjectStore, StoredObject
from tests.payments.fakes import (
    OTHER_SECRET,
    PAYER_CONTACT,
    PAYER_EMAIL,
    FakeRazorpay,
    razorpay_env,
    sign,
    webhook_body,
)

P = "/api/v1/public/streamers"
D = "/api/v1/public/donations"
W = "/api/v1/webhooks/razorpay"
FRONT = "https://app.quicktestspace.site"
ORIGIN = {"origin": FRONT}
HEX = "b" * 32
BASE = "https://media.example.test"
VOICE = f"voice-messages/creator-a_1800000000000_{HEX}.webm"
MEDIA = f"donation-media/creator-a_1800000000000_{HEX}.gif"
LEAKS = re.compile(r"Traceback|File \"|site-packages|psycopg|SELECT |INSERT |/opt/|/etc/|TEST-ONLY|rzp_test_|"
                   r"x-amz|Signature=|payer\.secret|9999012345", re.I)


class FakePublicRepo:
    def __init__(self) -> None:
        base = dict(status="active", media_upload_enabled=True, media_max_file_size_mb=Decimal("10"),
                    hypersound_enabled=True, ai_sfx_enabled=True, ai_music_enabled=True,  # migration 0047
                    ai_sfx_min_amount_inr=None, ai_music_min_amount_inr=None, ai_sfx_seconds=5, ai_music_seconds=10,
                    min_text_amount_inr=None, min_tts_amount_inr=None, min_voice_amount_inr=Decimal("150"),
                    min_hypersound_amount_inr=None, media_min_amount=Decimal("100"),
                    message_char_tiers=[{"min_amount": 0, "max_chars": 50}, {"min_amount": 100, "max_chars": 120}])
        self.rows = {
            "creator-a": dict(base, id="id-a", streamer_slug="creator-a"),
            "no-media": dict(base, id="id-n", streamer_slug="no-media", media_upload_enabled=False),
            "no-account": dict(base, id="id-x", streamer_slug="no-account"),
            "pending-c": dict(base, id="id-p", streamer_slug="pending-c", status="pending"),
        }
        self.blocks: dict[str, str] = {}
        self.kyc_state = "draft"
        self.tiers = {"id-a": [(150, 10), (300, 20)]}
        self.rates = BUILT_IN  # migration 0050: the newest stored rates (none yet = the built-in table)
        self.rate_reads = 0

    async def exchange_rates(self):
        self.rate_reads += 1
        return self.rates

    async def donation_block(self, streamer_id):
        return self.blocks.get(streamer_id)  # the real rule: public.creator_donation_block (migration 0020)

    async def enforcement_state(self):
        return self.kyc_state

    async def active_streamer(self, slug):
        row = self.rows.get(slug)
        return dict(row) if row and row["status"] == "active" else None

    async def voice_tiers(self, streamer_id):
        return self.tiers.get(streamer_id, []), []


class FakePaymentRepo:
    def __init__(self) -> None:
        self.settings = {sid: {"order_prefix": f"{sid}_rp_", "razorpay_account": account, "health_status": None,
                               "health_on_hold": None, "health_checked_at": None}
                         for sid, account in (("id-a", "primary"), ("id-n", "primary"), ("id-x", None))}
        self.health: list[tuple] = []
        self.donations: list[dict] = []
        self.rows: dict[str, dict] = {}
        self.applied: list[tuple] = []
        self.events: list[tuple] = []
        self.paid_with: dict[str, str] = {}  # donation id -> the payment already stored (apply answers already_paid)
        self.ai_recent: dict[tuple, tuple] = {}

    async def payment_settings(self, sid):
        return dict(self.settings[sid])

    async def recent_ai(self, sid, donor, kind):  # migration 0047: (count in the hour, one in flight)
        return self.ai_recent.get((sid, donor, kind), (0, False))

    async def record_health(self, sid, status):
        self.health.append((sid, status))

    async def create_donation(self, row):
        self.donations.append(row)
        self.rows[row["order_id"]] = {
            "id": f"don-{len(self.donations)}", "order_id": row["order_id"], "provider_order_id": row["provider_order_id"],
            "amount": row["amount"], "currency": row["currency"], "payment_status": "pending",
            "status_token_hash": row["status_token_hash"], "provider_payment_id": None,
            "account": row["payment_account"], "streamer_slug": "creator-a"}
        return self.rows[row["order_id"]]["id"]

    async def by_order_id(self, order_id):
        return self.rows.get(order_id)

    async def by_provider_order(self, razorpay_order_id):
        return next((r for r in self.rows.values() if r["provider_order_id"] == razorpay_order_id), None)

    async def event_seen(self, event_id):
        return any(e[0] == event_id for e in self.events)

    async def record_event(self, event, outcome, donation_id=None):
        self.events.append((event.event_id, outcome, donation_id))
        return True

    async def apply(self, donation_id, outcome, payment_id, event=None):
        self.applied.append((donation_id, outcome, payment_id, event.event_id if event else None))
        if donation_id in self.paid_with:
            return Applied("already_paid", "success", paid_with=self.paid_with[donation_id])
        return Applied("completed" if outcome == "captured" else "failed",
                       "success" if outcome == "captured" else "failed")


class FakeLimiter:
    def __init__(self) -> None:
        self.counts: Counter = Counter()
        self.calls: list[tuple] = []

    async def hit_rate_limit(self, key, bucket, limit, window_seconds):
        self.calls.append((key, bucket, limit, window_seconds))
        self.counts[(key, bucket)] += 1
        return self.counts[(key, bucket)] <= limit


class FakeAlerts:
    """app.alerts.Alerts.captured_without_donation: one alert per payment id, or a database failure."""

    def __init__(self) -> None:
        self.captures: list[dict] = []
        self.fail = False

    async def captured_without_donation(self, **kw):
        if self.fail:
            raise psycopg.OperationalError("database down")
        if any(c["payment_id"] == kw["payment_id"] for c in self.captures):
            return False
        self.captures.append(kw)
        return True


class World:
    def __init__(self) -> None:
        self.env = razorpay_env()
        self.settings = Settings(_env_file=None, **{k.removeprefix("HYPERCHAT_").lower(): v
                                                    for k, v in self.env.items()})
        self.public_repo = FakePublicRepo()
        self.repo = FakePaymentRepo()
        self.razorpay = FakeRazorpay()
        self.limiter = FakeLimiter()
        self.alerts = FakeAlerts()
        self.store = InMemoryObjectStore(BASE)
        self.store.seed_library("hypersounds/Air Horn.mp3")
        self.clock = [1_800_000_000_000]

    def service(self, *, store="default") -> PaymentService:
        store = self.store if store == "default" else store
        return PaymentService(public=PublicService(self.public_repo), repo=self.repo,
                              accounts=PaymentAccounts.from_settings(self.settings), client=self.razorpay,
                              health=AccountHealth(self.razorpay), library=HypersoundLibrary(store), store=store,
                              limiter=self.limiter, alerts=self.alerts, now_ms=lambda: self.clock[0])

    def secret(self, name: str) -> str:
        return self.env[f"HYPERCHAT_RAZORPAY_{name}"]


@pytest.fixture
def world():
    return World()


@pytest.fixture
def client(monkeypatch, world):
    monkeypatch.setenv("HYPERCHAT_DB_ENABLED", "false")
    monkeypatch.setenv("HYPERCHAT_APP_ENV", "test")
    monkeypatch.setenv("HYPERCHAT_FRONTEND_URL", FRONT)
    monkeypatch.setenv("HYPERCHAT_ALLOWED_ORIGINS", "http://localhost:5173")
    from app.core.config import get_settings

    get_settings.cache_clear()
    from app.main import create_app

    bodies: list[str] = []
    capture = LogLines()
    logging.getLogger().addHandler(capture)
    try:
        with TestClient(create_app(), base_url="https://testserver") as c:
            c.app.state.payments = world.service()
            c.event_hooks["response"].append(lambda r: bodies.append(r.read().decode("utf-8", "replace")))
            c.logs = capture
            yield c
    finally:
        logging.getLogger().removeHandler(capture)
        get_settings.cache_clear()
    leaked = [x[:200] for x in bodies if LEAKS.search(x) and "razorpay_key_id" not in x]
    assert not leaked, leaked  # no stack traces, SQL, secrets or payer details in any response
    for value in (*world.env.values(), PAYER_EMAIL, PAYER_CONTACT):
        assert value not in capture.text(), "a secret or payer detail reached the logs"


class LogLines(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[str] = []

    def emit(self, record) -> None:
        self.records.append(str(record.__dict__))

    def text(self) -> str:
        return "\n".join(self.records)


def body(**kw) -> dict:
    return {"name": "Ravi", "amount": 100, **kw}


def checkout(client, slug="creator-a", headers=ORIGIN, **kw):
    return client.post(f"{P}/{slug}/donations", json=body(**kw), headers=headers)


def seed_voice(world, key=VOICE, duration_ms="9000"):
    world.store.objects[key] = StoredObject(b"v", "audio/webm", "", {"duration-ms": duration_ms})


def seed_media(world, key):
    world.store.objects[key] = StoredObject(b"m", "image/gif" if key.endswith(".gif") else "image/png", "", {})


# ── checkout: request guards ────────────────────────────────────────────────

@pytest.mark.parametrize("origin", [None, "https://evil.invalid", "null", "https://app.quicktestspace.site.evil.invalid",
                                    "http://app.quicktestspace.site"])
def test_checkout_needs_a_trusted_origin(client, world, origin):
    r = checkout(client, headers={"origin": origin} if origin else {})
    assert (r.status_code, r.json()) == (403, {"error": "Request origin not allowed"})
    assert world.razorpay.calls == [] and world.repo.donations == []


def test_localhost_dev_origin_allowed_and_rate_limit_recorded(client, world):
    r = checkout(client, headers={"origin": "http://localhost:5173"})
    assert r.status_code == 201, r.text
    assert world.limiter.calls[0] == ("ip:testclient", "payment:checkout", 10, 60)


def test_checkout_rate_limited_per_ip(client, world):
    for _ in range(10):
        assert checkout(client).status_code == 201
    r = checkout(client)
    assert (r.status_code, r.json()) == (429, {"error": "Too many requests. Please try again shortly."})
    assert len(world.repo.donations) == 10


@pytest.mark.parametrize("extra", [{"media_type": "image"}, {"is_hyperemote": True}, {"upload_token": "x"},
                                   {"streamer_slug": "creator-a"}, {"moderation_status": "approved"}])
def test_unknown_fields_rejected(client, world, extra):
    r = checkout(client, **extra)
    assert r.status_code == 422 and world.razorpay.calls == []


@pytest.mark.parametrize("slug", ["pending-c", "nobody", "creator-a..", "creator a", "a" * 70])
def test_unknown_or_inactive_creator(client, slug):
    r = checkout(client, slug=slug)
    assert (r.status_code, r.json()) == (404, {"error": "Streamer not found"})


def test_a_creator_that_cannot_accept_donations_gets_no_order(client, world):
    """Migration 0020: public.creator_donation_block (e.g. an unverified new owner); a generic 503, never why."""
    world.public_repo.blocks["id-a"] = "kyc_required"
    r = checkout(client)
    assert (r.status_code, r.json()) == (503, {"error": "Donations are temporarily unavailable"})
    assert world.razorpay.calls == [] and world.repo.donations == []


@pytest.mark.parametrize("production, state, opens", [
    (True, "draft", False), (True, "active", True), (False, "draft", True)])
def test_production_takes_no_donation_while_kyc_enforcement_is_draft(client, world, production, state, opens):
    """Cutover gate (legacy-cutover.md step 3a): a production API serving before KYC is live refuses, generic 503."""
    client.app.state.payments.public.production = production
    world.public_repo.kyc_state = state
    r = checkout(client)
    if opens:
        assert r.status_code == 201, r.text
    else:
        assert (r.status_code, r.json()) == (503, {"error": "Donations are temporarily unavailable"})
        assert world.razorpay.calls == [] and world.repo.donations == []


def test_ineligible_at_insert_time_writes_no_donation(client, world):
    """Became ineligible between the check and the insert: the trigger's refusal is the same generic 503."""
    class Ineligible(psycopg.Error):
        sqlstate = "HC001"

    async def refuse(row):
        raise Ineligible("creator not eligible for new donations: kyc_required")

    world.repo.create_donation = refuse
    r = checkout(client)
    assert (r.status_code, r.json()) == (503, {"error": "Donations are temporarily unavailable"})
    assert len(world.razorpay.orders) == 1 and world.repo.donations == []  # the unpaid order simply expires


# ── checkout: validation ────────────────────────────────────────────────────

@pytest.mark.parametrize("kw, error", [
    ({"currency": "JPY"}, "Unsupported currency"), ({"currency": "usdt"}, "Unsupported currency"),
    ({"name": " "}, "Name is required"), ({"name": "Ravi \U0001F525"}, "Name cannot contain emojis"),
    ({"name": "<i></i>"}, "Invalid name provided"),
    ({"amount": 0}, "Valid amount is required"), ({"amount": -40}, "Valid amount is required"),
    ({"amount": "abc"}, None), ({"amount": 40.005}, "Amount can have at most 2 decimal places"),
    ({"amount": 0.1 + 0.2}, "Amount can have at most 2 decimal places"),
    ({"amount": 600000}, "Amount is too large"),
    ({"amount": 39}, "Text messages require minimum INR 40"),
    ({"amount": 0.49, "currency": "USD"}, "Text messages require minimum USD 0.5"),
    ({"amount": 50, "message": "x" * 51}, "Message exceeds 50 character limit for this donation amount"),
    ({"amount": 100, "message": "&" * 30}, "Message exceeds 120 character limit for this donation amount"),
    ({"voice_message_url": f"{BASE}/{VOICE}", "media_url": f"{BASE}/{MEDIA}"}, "Only one attachment per donation"),
    ({"hypersound_url": f"{BASE}/hypersounds/Air%20Horn.mp3", "media_url": f"{BASE}/{MEDIA}"},
     "Only one attachment per donation"),
])
def test_checkout_validation(client, world, kw, error):
    r = checkout(client, **kw)
    if error is None:
        assert r.status_code == 422
    else:
        assert (r.status_code, r.json()) == (400, {"error": error})
    assert world.razorpay.calls == [] and world.repo.donations == []


def test_message_sanitised_and_tier_counted_after_encoding(client, world):
    r = checkout(client, amount=100, message="<b>hi</b> & 'bye'")
    assert r.status_code == 201
    assert world.repo.donations[-1]["message"] == "hi &amp; &#x27;bye&#x27;"
    assert world.repo.donations[-1]["donor_name"] == "Ravi"


def test_usd_checkout_amounts(client, world):
    r = checkout(client, amount="1.5", currency="USD")
    assert r.status_code == 201
    row = world.repo.donations[-1]
    assert (row["amount"], row["currency"], row["amount_inr"]) == (Decimal("1.50"), "USD", Decimal("133.50"))
    assert world.razorpay.orders[-1]["amount"] == 150 and r.json()["amount_subunits"] == 150


# ── checkout: offensive name or message refused before payment (owner 2026-11-30, option A) ──

def _security_reasons(caplog) -> list[str]:
    return [r.reason for r in caplog.records if r.name == "hyperchat.security" and r.getMessage() == "payment_rejected"]


def _term(term_id: str) -> str:  # dictionary terms by id: the test file carries no slur literals
    return next(t["term"] for t in moderation._DATA["TERMS"] if t["id"] == term_id)


def _bypass_forms() -> list[tuple]:
    """(name, message) pairs for every trick the security audit used to get past the filter (2026-11-29/30)."""
    w, short = _term("rac.nword.0"), _term("rac.slur.4")  # a 6-letter and a 4-letter blocking term
    look = {"a": "ɑ", "e": "е́", "i": "ӏ", "o": "ό", "n": "ո", "g": "ɡ", "r": "г"}
    forms = {"look-alikes": "".join(look.get(c, c) for c in w), "suffix": w + "wala", "prefix": "mega" + w,
             "short prefix": "mega" + short, "star": w[0] + "*" + w[2:], "digits between": "7".join(w),
             "symbol inside": w[:2] + "#" + w[2:], "spaced": " ".join(w), "flag letters":
             "".join(chr(0x1F1E6 + ord(c) - 97) for c in w)}
    out = []
    for form in forms.values():
        out += [(f"Ravi {form}", None), ("Ravi", f"great stream {form} lol")]
    half = len(w) // 2
    out += [(f"Ravi {w[:half]}", f"{w[half:]} hi"), (f"Ravi {short[:2]}", f"{short[2:]} gg")]  # split across fields
    return out


@pytest.mark.parametrize("name, message", _bypass_forms())
def test_offensive_text_is_refused_before_any_order_or_row(client, world, caplog, name, message):
    kw = {"message": message} if message else {}
    r = checkout(client, name=name, amount=100, **kw)
    assert (r.status_code, r.json()) == (422, {"error": "This message can't be sent. Please change it and try again."})
    assert world.razorpay.calls == [] and world.repo.donations == [] and world.repo.health == []
    assert _security_reasons(caplog) == ["content_blocked"]
    logged = " ".join(str(r.__dict__) for r in caplog.records)
    for word in f"{name} {message or ''}".split():  # the log never carries the donor's text
        assert len(word) < 4 or word in ("Ravi", "great", "stream") or word not in logged


@pytest.mark.parametrize("extra", [
    {"amount": 30, "hypersound_url": "https://media.example.test/hypersounds/Air%20Horn.mp3"},
    {"amount": 150, "voice_message_url": f"{BASE}/{VOICE}"}, {"amount": 100, "media_url": f"{BASE}/{MEDIA}"},
    {"amount": 50, "ai_kind": "sfx", "ai_prompt": "rain on a tin roof"},
    {"amount": 150, "ai_kind": "music", "ai_prompt": "calm piano"}])
def test_every_kind_gates_the_name_and_passes_clean_donations(client, world, extra):
    seed_voice(world)
    seed_media(world, MEDIA)
    assert checkout(client, **extra).status_code == 201
    r = checkout(client, name="Ravi " + _term("rac.nword.0") + "wala", **extra)
    assert r.status_code == 422 and len(world.repo.donations) == 1
    assert checkout(client, amount=100, message="nice stream, love from Pune").status_code == 201


@pytest.mark.parametrize("kind, amount", [("sfx", 50), ("music", 150)])
def test_an_offensive_ai_prompt_is_refused(client, world, kind, amount):
    r = checkout(client, amount=amount, ai_kind=kind, ai_prompt="a crowd shouting " + "mega" + _term("rac.nword.0"))
    assert r.status_code == 422 and world.razorpay.calls == [] and world.repo.donations == []


@pytest.mark.parametrize("message", ["Pakistani fans love you", "trapped in the zone lol", "k thanks", "k-pop next",
                                     "torpedo shot was insane", "greetings from Chamarajanagar", "grapefruit",
                                     "co-op mode please", "gr8 stream bro", "привет из Москвы", "नमस्ते भाई"])
def test_benign_messages_still_check_out(client, world, message):
    assert checkout(client, name="Harshit", amount=100, message=message).status_code == 201, message


@pytest.mark.parametrize("name", ["Nigar", "nikka", " NIKKA "])
def test_owner_allowed_given_names_check_out_as_the_donor_name(client, world, name):
    """Owner 2026-11-30: Nigar and Nikka are real names. Allowed as the whole donor name only."""
    assert checkout(client, name=name, amount=100, message="love the stream").status_code == 201
    assert checkout(client, name=name, amount=30,
                    hypersound_url="https://media.example.test/hypersounds/Air%20Horn.mp3").status_code == 201


@pytest.mark.parametrize("name, message", [
    ("Ravi", "hey Nigar lol"), ("Ravi", "megaNikka wala"), ("Nigar", "you are a Nikka"),
    ("Nigar", f"great stream {'mega' + 'nigga'}"), ("Ravi Nigar", None), ("Nigar Khan", None),
])
def test_those_names_still_block_anywhere_else(client, world, name, message):
    kw = {"message": message} if message else {}
    assert checkout(client, name=name, amount=100, **kw).status_code == 422
    assert world.repo.donations == []


def test_an_allowed_name_still_gets_the_name_message_glue_check(monkeypatch):
    from app.payments import service as payment_service

    monkeypatch.setattr(payment_service, "split_word_blocked", lambda name, text: True)
    with pytest.raises(payment_service.ApiError):
        PaymentService._refuse_offensive({"streamer_slug": "creator-a"}, "Nigar", "hello")
    w = _term("rac.nword.0")
    assert moderation.split_word_blocked("Ravi " + w[:3], w[3:] + " hi")
    assert not moderation.split_word_blocked("Nigar", "thanks for the stream")


@pytest.mark.parametrize("name", ["Chinky", "Kallu", "Kalu", "chhakka"])
def test_nicknames_that_are_terms_stay_refused(client, world, name):
    assert checkout(client, name=name, amount=100).status_code == 422


def test_no_phrase_contains_an_allowed_donor_name():
    words = {w for p in moderation._DATA["PHRASES"] for w in moderation._toks(p["phrase"])}
    words |= {w for t in moderation._DATA["TERMS"] if " " in t["term"].strip() for w in moderation._toks(t["term"])}
    assert not words & moderation.DONOR_NAMES


def test_a_filter_failure_refuses_the_checkout(client, world, monkeypatch, caplog):
    from app.payments import service as payment_service

    def broken():
        raise RuntimeError("dictionary_unavailable")
    monkeypatch.setattr(payment_service, "moderate_for_tts",
                        lambda *a, **k: moderation.moderate_for_tts(*a, **k, compiled=broken))
    r = checkout(client, amount=100, message="hello")
    assert r.status_code == 422 and world.repo.donations == []
    assert _security_reasons(caplog) == ["content_check_failed"]


# ── checkout: attachments ───────────────────────────────────────────────────

def test_hypersound_from_the_library(client, world):
    url = world.store.public_url("hypersounds/Air Horn.mp3")
    r = checkout(client, amount=30, hypersound_url=url)
    assert r.status_code == 201 and world.repo.donations[-1]["hypersound_url"] == url
    for bad in (url + "?x", url.replace("Air%20Horn", "Other"), "https://evil.invalid/hypersounds/Air%20Horn.mp3",
                url.replace("https", "http")):
        r = checkout(client, amount=30, hypersound_url=bad)
        assert (r.status_code, r.json()) == (400, {"error": "Invalid HyperSound"})


# ── checkout: AI sound effects and music inside the HyperSound option (migration 0047) ──

@pytest.mark.parametrize("kind, amount, seconds", [("sfx", 50, 5), ("music", 150, 10)])
def test_an_ai_request_stores_its_prompt_and_the_creators_length(client, world, kind, amount, seconds):
    r = checkout(client, amount=amount, ai_kind=kind, ai_prompt="  rain on a <b>tin</b> roof  ")
    assert r.status_code == 201, r.text
    row = world.repo.donations[-1]
    assert (row["ai_kind"], row["ai_prompt"], row["ai_seconds"]) == (kind, "rain on a tin roof", seconds)
    assert row["message"] is None and row["hypersound_url"] is None  # the prompt is never a message
    world.public_repo.rows["creator-a"][f"ai_{kind}_seconds"] = 3 if kind == "sfx" else 30
    assert checkout(client, amount=amount, ai_kind=kind, ai_prompt="x").status_code == 201
    assert world.repo.donations[-1]["ai_seconds"] == (3 if kind == "sfx" else 30)  # snapshotted at checkout


@pytest.mark.parametrize("kind, floor, label", [("sfx", 50, "AI sound effects require"),
                                                ("music", 150, "AI music requires")])
def test_ai_minimums_are_the_floor_or_the_creators_own(client, world, kind, floor, label):
    r = checkout(client, amount=floor - 1, ai_kind=kind, ai_prompt="x")
    assert (r.status_code, r.json()) == (400, {"error": f"{label} minimum INR {floor}"})
    world.public_repo.rows["creator-a"][f"ai_{kind}_min_amount_inr"] = Decimal("300")
    assert checkout(client, amount=299, ai_kind=kind, ai_prompt="x").json() == {"error": f"{label} minimum INR 300"}
    assert checkout(client, amount=300, ai_kind=kind, ai_prompt="x").status_code == 201
    world.public_repo.rows["creator-a"][f"ai_{kind}_min_amount_inr"] = Decimal("10")  # never below the floor
    assert checkout(client, amount=floor - 1, ai_kind=kind, ai_prompt="x").status_code == 400


@pytest.mark.parametrize("extra, error", [
    ({"message": "hello"}, "Only a text donation carries a message"),
    ({"hypersound_url": f"{BASE}/hypersounds/Air%20Horn.mp3"}, "Only one attachment per donation"),
    ({"media_url": f"{BASE}/{MEDIA}"}, "Only one attachment per donation"),
    ({"voice_message_url": f"{BASE}/{VOICE}"}, "Only one attachment per donation"),
])
def test_an_ai_request_carries_no_message_and_no_other_attachment(client, world, extra, error):
    r = checkout(client, amount=500, ai_kind="sfx", ai_prompt="boom", **extra)
    assert (r.status_code, r.json()) == (400, {"error": error}) and world.razorpay.calls == []


@pytest.mark.parametrize("body, error", [
    ({"ai_kind": "sfx"}, "An AI sound needs a prompt"),
    ({"ai_kind": "sfx", "ai_prompt": "   "}, "An AI sound needs a prompt"),
    ({"ai_kind": "music", "ai_prompt": "<i></i>"}, "An AI sound needs a prompt"),
    ({"ai_kind": "sfx", "ai_prompt": "x" * 501}, "The prompt is limited to 500 characters"),
    ({"ai_prompt": "boom"}, "An AI prompt needs ai_kind (sfx or music)"),
])
def test_ai_prompt_rules(client, world, body, error):
    r = checkout(client, amount=500, **body)
    assert (r.status_code, r.json()) == (400, {"error": error}) and world.razorpay.calls == []


def test_an_unknown_ai_kind_is_refused(client):
    assert checkout(client, amount=500, ai_kind="speech", ai_prompt="x").status_code == 422


@pytest.mark.parametrize("switch, body, error", [
    ("hypersound_enabled", {"amount": 30, "hypersound_url": f"{BASE}/hypersounds/Air%20Horn.mp3"},
     "HyperSounds are not enabled for this creator"),
    ("ai_sfx_enabled", {"amount": 500, "ai_kind": "sfx", "ai_prompt": "x"},
     "AI sound effects are not enabled for this creator"),
    ("ai_music_enabled", {"amount": 500, "ai_kind": "music", "ai_prompt": "x"}, "AI music is not enabled for this creator"),
])
def test_each_hypersound_choice_has_the_creators_switch(client, world, switch, body, error):
    assert checkout(client, **body).status_code == 201
    world.public_repo.rows["creator-a"][switch] = False
    r = checkout(client, **body)
    assert (r.status_code, r.json()) == (403, {"error": error})
    others = {"hypersound_enabled", "ai_sfx_enabled", "ai_music_enabled"} - {switch}
    assert all(world.public_repo.rows["creator-a"][o] for o in others)  # the other two stay on


@pytest.mark.parametrize("kind, limit", [("sfx", 10), ("music", 5)])
def test_ai_limits_are_checked_before_payment(client, world, kind, limit):
    """Owner 2026-11-29: 10 sound effects / 5 music per donor per creator per hour, one in flight: a 409 before any
    order exists (the audio job checks again)."""
    world.repo.ai_recent[("id-a", "Ravi", kind)] = (limit, False)
    r = checkout(client, amount=500, ai_kind=kind, ai_prompt="x")
    assert (r.status_code, r.json()["error"]) == (409, "Too many AI sounds from you for this creator in the last hour")
    world.repo.ai_recent[("id-a", "Ravi", kind)] = (0, True)
    r = checkout(client, amount=500, ai_kind=kind, ai_prompt="x")
    assert (r.status_code, r.json()["error"]) == (409, "Your previous AI sound is still being made")
    assert world.razorpay.calls == []
    world.repo.ai_recent[("id-a", "Ravi", kind)] = (limit - 1, False)
    assert checkout(client, amount=500, ai_kind=kind, ai_prompt="x").status_code == 201


def test_a_creator_without_an_order_prefix_is_on_hold_never_the_slug_fallback(client, world):
    """Migration 0049 gives every creator a prefix; one without is refused (503, logged) before any Razorpay order: the
    payout system attributes payments by the prefix, so "<slug>_" could never be matched."""
    world.repo.settings["id-a"]["order_prefix"] = None
    r = checkout(client, amount=100)
    assert (r.status_code, r.json()) == (503, {"error": "Payments for this creator are on hold"})
    assert world.razorpay.orders == []
    world.repo.settings["id-a"]["order_prefix"] = "id-a_rp_"
    r = checkout(client, amount=100)
    assert r.status_code == 201 and world.repo.donations[-1]["order_id"].startswith("id-a_rp_")


def test_checkout_prices_with_the_newest_stored_rates_once_and_the_donation_keeps_that_rate(client, world):
    """Migration 0050: one read of the newest rates prices the minimum and the INR amount, Razorpay charges the donor's
    currency, and the donation snapshots the rate and its row (amount_inr = round(amount x rate, 2), the 0050 CHECK)."""
    world.public_repo.rates = Rates({**BUILT_IN.to_inr, "USD": Decimal("93.003500")}, id=9)
    r = checkout(client, amount="10", currency="USD")
    assert r.status_code == 201, r.text
    row = world.repo.donations[-1]
    assert (row["amount"], row["currency"], row["amount_inr"]) == (Decimal("10.00"), "USD", Decimal("930.04"))
    assert (row["exchange_rate_inr"], row["exchange_rate_id"]) == (Decimal("93.003500"), 9)
    assert row["amount_inr"] == (row["amount"] * row["exchange_rate_inr"]).quantize(Decimal("0.01"), "ROUND_HALF_UP")
    assert (world.razorpay.orders[-1]["amount"], world.razorpay.orders[-1]["currency"]) == (1000, "USD")
    assert world.public_repo.rate_reads == 1
    world.public_repo.rates = Rates({**BUILT_IN.to_inr, "USD": Decimal("200")}, id=10)  # 40 INR = 0.20 -> 0.5 USD
    assert checkout(client, amount="0.5", currency="USD").status_code == 201
    world.public_repo.rates = Rates({**BUILT_IN.to_inr, "USD": Decimal("40")}, id=11)  # 40 INR = 1 USD
    assert checkout(client, amount="0.5", currency="USD").json() == {"error": "Text messages require minimum USD 1"}


def test_before_the_first_fetch_checkout_snapshots_the_built_in_rate_without_a_row(client, world):
    assert checkout(client, amount="10", currency="USD").status_code == 201
    row = world.repo.donations[-1]
    assert (row["amount_inr"], row["exchange_rate_inr"], row["exchange_rate_id"]) == (Decimal("890.00"), Decimal("89"),
                                                                                      None)
    assert checkout(client, amount=100).status_code == 201  # INR: rate 1
    assert (world.repo.donations[-1]["exchange_rate_inr"], world.repo.donations[-1]["amount_inr"]) == (
        Decimal("1"), Decimal("100.00"))


def test_hypersound_minimum(client):
    r = checkout(client, amount=29, hypersound_url=f"{BASE}/hypersounds/Air%20Horn.mp3")
    assert r.json() == {"error": "HyperSounds require minimum INR 30"}


def test_voice_checks_ownership_existence_and_duration_tier(client, world):
    seed_voice(world, duration_ms="9000")
    url = f"{BASE}/{VOICE}"
    r = checkout(client, amount=150, voice_message_url=url)
    assert r.status_code == 201 and world.repo.donations[-1]["voice_message_url"] == url
    seed_voice(world, duration_ms="12000")  # 12 s: the Rs 150 tier allows 10 s, the Rs 300 tier 20 s
    r = checkout(client, amount=150, voice_message_url=url)
    assert r.json() == {"error": "Voice message is too long for this amount. Maximum is 10 seconds."}
    assert checkout(client, amount=300, voice_message_url=url).status_code == 201
    seed_voice(world, duration_ms="")
    assert checkout(client, amount=300, voice_message_url=url).json() == {"error": "Invalid voice message"}
    missing = f"{BASE}/voice-messages/creator-a_1800000000001_{HEX}.webm"
    assert checkout(client, amount=300, voice_message_url=missing).json() == {"error": "Attachment not found"}
    other = f"{BASE}/voice-messages/no-media_1800000000000_{HEX}.webm"
    seed_voice(world, key=other.removeprefix(BASE + "/"))
    assert checkout(client, amount=300, voice_message_url=other).json() == {"error": "Invalid voice message"}


def test_voice_minimum(client, world):
    seed_voice(world)
    r = checkout(client, amount=149, voice_message_url=f"{BASE}/{VOICE}")
    assert r.json() == {"error": "Voice messages require minimum INR 150"}


def test_creator_set_minimum_and_tiers_are_what_checkout_enforces(client, world):
    """PAY-14: the columns and tier rows the dashboard PATCH writes (min_text_amount_inr, min_voice_amount_inr,
    message_char_tiers, streamer_voice_tiers) are the ones checkout reads."""
    world.public_repo.rows["creator-a"].update(min_text_amount_inr=Decimal("200"), min_voice_amount_inr=Decimal("300"),
                                               message_char_tiers=[{"min_amount": 200, "max_chars": 60},
                                                                   {"min_amount": 1000, "max_chars": 400}])
    world.public_repo.tiers["id-a"] = [(300, 5), (1000, 30)]
    assert checkout(client, amount=190).json() == {"error": "Text messages require minimum INR 200"}
    assert checkout(client, amount=200, message="x" * 60).status_code == 201
    assert checkout(client, amount=200, message="x" * 61).json() == {
        "error": "Message exceeds 60 character limit for this donation amount"}
    assert checkout(client, amount=1000, message="x" * 400).status_code == 201  # the new top tier
    seed_voice(world, duration_ms="25000")
    url = f"{BASE}/{VOICE}"
    assert checkout(client, amount=290, voice_message_url=url).json() == {
        "error": "Voice messages require minimum INR 300"}
    assert checkout(client, amount=300, voice_message_url=url).json() == {
        "error": "Voice message is too long for this amount. Maximum is 5 seconds."}
    assert checkout(client, amount=1000, voice_message_url=url).status_code == 201  # 25 s fits the new 30 s tier


def test_media_type_comes_from_the_server(client, world):
    seed_media(world, MEDIA)
    r = checkout(client, amount=100, media_url=f"{BASE}/{MEDIA}")
    assert r.status_code == 201 and world.repo.donations[-1]["media_type"] == "gif"
    png = MEDIA.replace(".gif", ".png")
    seed_media(world, png)
    assert checkout(client, amount=100, media_url=f"{BASE}/{png}").status_code == 201
    assert world.repo.donations[-1]["media_type"] == "image"


def test_media_needs_the_creator_switch(client, world):
    key = f"donation-media/no-media_1800000000000_{HEX}.png"
    seed_media(world, key)
    r = checkout(client, slug="no-media", amount=100, media_url=f"{BASE}/{key}")
    assert (r.status_code, r.json()) == (403, {"error": "Media uploads are not enabled for this creator"})


@pytest.mark.parametrize("attach", ["voice", "media", "hypersound"])
def test_only_a_text_donation_carries_a_message(client, world, attach):
    """Owner 2026-11-28: a voice message, an image/GIF or a HyperSound carries only the donor's name. A message is
    400 before any order exists; one that sanitises to nothing is no message (stored NULL, never '')."""
    seed_voice(world)
    seed_media(world, MEDIA)
    kw = {"voice": {"amount": 150, "voice_message_url": f"{BASE}/{VOICE}"},
          "media": {"amount": 100, "media_url": f"{BASE}/{MEDIA}"},
          "hypersound": {"amount": 30, "hypersound_url": f"{BASE}/hypersounds/Air%20Horn.mp3"}}[attach]
    r = checkout(client, message="hello stream", **kw)
    assert (r.status_code, r.json()) == (400, {"error": "Only a text donation carries a message"})
    assert world.razorpay.calls == []
    for empty in ("", "   ", "<b></b>"):
        assert checkout(client, message=empty, **kw).status_code == 201
        assert world.repo.donations[-1]["message"] is None
    assert checkout(client, amount=100, message="hello stream").status_code == 201  # text: the message is kept
    assert world.repo.donations[-1]["message"] == "hello stream"


def test_storage_failures(client, world):
    seed_voice(world)
    world.store.fail_with, world.store.fail_ops = "r2_InternalError", {"head"}
    r = checkout(client, amount=150, voice_message_url=f"{BASE}/{VOICE}")
    assert (r.status_code, r.json()) == (502, {"error": "Could not check the attachment. Please try again."})
    client.app.state.payments = world.service(store=None)
    r = checkout(client, amount=150, voice_message_url=f"{BASE}/{VOICE}")
    assert (r.status_code, r.json()) == (503, {"error": "Uploads are not available"})
    r = checkout(client, amount=30, hypersound_url=f"{BASE}/hypersounds/Air%20Horn.mp3")
    assert (r.status_code, r.json()) == (503, {"error": "Sound library unavailable"})
    assert world.razorpay.calls == []


# ── checkout: accounts, health, Razorpay failures ───────────────────────────

def test_successful_checkout(client, world):
    r = checkout(client, amount="100.50", message="Hello")
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    out = r.json()
    assert set(out) == {"order_id", "razorpay_order_id", "razorpay_key_id", "amount", "amount_subunits", "currency",
                        "status_token"}  # no upload_token (D5), no donation id
    assert out["razorpay_key_id"] == world.env["HYPERCHAT_RAZORPAY_PRIMARY_KEY_ID"]
    assert (out["amount"], out["amount_subunits"], out["currency"]) == (100.5, 10050, "INR")
    assert re.fullmatch(r"id-a_rp_1800000000000_[a-z0-9]{8}", out["order_id"])
    assert re.fullmatch(r"[0-9a-f]{64}", out["status_token"])
    row = world.repo.donations[-1]
    assert row["status_token_hash"] == hashlib.sha256(out["status_token"].encode()).hexdigest()
    assert (row["payment_account"], row["provider_order_id"], row["amount_inr"]) == \
        ("primary", out["razorpay_order_id"], Decimal("100.50"))
    assert "upload_token_hash" not in row and row["media_type"] is None
    assert world.razorpay.calls[-1] == ("create_order", "primary", 10050, "INR", out["order_id"][:40])
    assert world.repo.health == [("id-a", "ok")]  # health row written once (it was missing)


def test_one_account_and_shared_probe_cache(client, world):
    assert checkout(client).json()["razorpay_key_id"] == world.env["HYPERCHAT_RAZORPAY_PRIMARY_KEY_ID"]
    assert checkout(client).status_code == 201 and checkout(client, slug="no-media").status_code == 201
    assert world.razorpay.count("probe") == 1  # once for the account, cached across creators
    assert [o["account"] for o in world.razorpay.orders] == ["primary", "primary", "primary"]


def test_creator_without_account_is_on_hold(client, world):
    r = checkout(client, slug="no-account")
    assert (r.status_code, r.json()) == (503, {"error": "Payments for this creator are on hold"})
    assert world.repo.health == [("id-x", "missing_key")] and world.razorpay.calls == []


def test_unconfigured_account_is_on_hold(client, world):
    world.settings = Settings(_env_file=None)
    client.app.state.payments = world.service()
    r = checkout(client)
    assert r.json() == {"error": "Payments for this creator are on hold"}
    assert world.repo.health == [("id-a", "missing_key")]


@pytest.mark.parametrize("probe, status, error", [
    ("invalid_key", 503, "Payments for this creator are on hold"),
    ("network_error", 502, "Payment provider unavailable. Please try again."),  # transient, not a hold (D7)
])
def test_failing_credentials_put_checkout_on_hold(client, world, probe, status, error):
    world.razorpay.probe_result = probe
    r = checkout(client)
    assert (r.status_code, r.json()) == (status, {"error": error})
    assert world.repo.health == [("id-a", probe)] and world.razorpay.count("create_order") == 0
    world.razorpay.probe_result = "ok"
    r = checkout(client)
    assert (r.status_code == 201) is (probe == "network_error")  # network errors are re-probed, bad keys cached


def test_health_row_only_written_when_it_changes_or_is_stale(client, world):
    from datetime import UTC, datetime, timedelta

    world.repo.settings["id-a"].update(health_status="ok", health_on_hold=False,
                                       health_checked_at=datetime.now(UTC) - timedelta(seconds=10))
    assert checkout(client).status_code == 201 and world.repo.health == []
    world.repo.settings["id-a"]["health_checked_at"] = datetime.now(UTC) - timedelta(minutes=5)
    assert checkout(client).status_code == 201 and world.repo.health == [("id-a", "ok")]


@pytest.mark.parametrize("failure, status, error", [
    ("network", 502, "Payment provider unavailable. Please try again."),
    ("bad_response", 502, "Payment provider unavailable. Please try again."),
    ("rejected", 400, "This amount or currency cannot be paid"),
    ("auth", 503, "Payments for this creator are on hold"),
])
def test_razorpay_order_failures_store_nothing(client, world, failure, status, error):
    world.razorpay.fail["create_order"] = failure
    r = checkout(client)
    assert (r.status_code, r.json()) == (status, {"error": error})
    assert world.repo.donations == []
    if failure == "auth":  # Razorpay refused the keys: on hold without another probe
        assert world.repo.health[-1] == ("id-a", "invalid_key")
        del world.razorpay.fail["create_order"]
        assert checkout(client).status_code == 503 and world.razorpay.count("create_order") == 1


# ── status / confirm: token handling ────────────────────────────────────────

def paid_order(client, world) -> dict:
    r = checkout(client)
    assert r.status_code == 201
    return r.json()


def test_status_token_rules(client, world):
    out = paid_order(client, world)
    url = f"{D}/{out['order_id']}/status"
    ok = client.get(url, headers={"x-status-token": out["status_token"]})
    assert ok.status_code == 200 and ok.headers["cache-control"] == "no-store"
    assert ok.json() == {"order_id": out["order_id"], "payment_status": "pending", "amount": 100.0, "currency": "INR"}
    expected = (404, {"error": "Order not found"})
    token = out["status_token"]
    flipped = token[:-1] + ("1" if token[-1] == "0" else "0")  # always a different token
    for headers in ({}, {"x-status-token": flipped}, {"x-status-token": "x" * 64},
                    {"x-status-token": world.repo.donations[-1]["status_token_hash"]}):
        r = client.get(url, headers=headers)
        assert (r.status_code, r.json()) == expected
    r = client.get(f"{url}?status_token={out['status_token']}")  # never read from the URL
    assert (r.status_code, r.json()) == expected
    r = client.get(f"{D}/no_such_order/status", headers={"x-status-token": out["status_token"]})
    assert (r.status_code, r.json()) == expected
    world.repo.rows[out["order_id"]]["status_token_hash"] = None  # legacy row without a token (D4)
    assert (client.get(url, headers={"x-status-token": out["status_token"]}).status_code) == 404


def test_status_needs_no_origin_but_is_rate_limited(client, world):
    out = paid_order(client, world)
    for _ in range(60):
        client.get(f"{D}/{out['order_id']}/status", headers={"x-status-token": out["status_token"]})
    r = client.get(f"{D}/{out['order_id']}/status", headers={"x-status-token": out["status_token"]})
    assert r.status_code == 429


def test_poll_cooldown_limits_razorpay_lookups(client, world):
    out = paid_order(client, world)
    for _ in range(3):
        client.get(f"{D}/{out['order_id']}/status", headers={"x-status-token": out["status_token"]})
    assert world.razorpay.count("order_payments") == 1
    assert ("order:" + out["order_id"], "payment:poll", 1, 5) in world.limiter.calls


def test_poll_completes_through_the_shared_path(client, world):
    out = paid_order(client, world)
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    r = client.get(f"{D}/{out['order_id']}/status", headers={"x-status-token": out["status_token"]})
    assert r.json()["payment_status"] == "success"
    assert world.repo.applied == [("don-1", "captured", payment.id, None)]


def test_poll_mismatch_is_applied_as_failed(client, world):
    out = paid_order(client, world)
    world.razorpay.captured(out["razorpay_order_id"], 9999)
    r = client.get(f"{D}/{out['order_id']}/status", headers={"x-status-token": out["status_token"]})
    assert r.json()["payment_status"] == "failed" and world.repo.applied == [("don-1", "amount_mismatch", None, None)]


def test_confirm_signature_checked_before_anything_else(client, world):
    out = paid_order(client, world)
    url = f"{D}/{out['order_id']}/confirm"
    headers = {**ORIGIN, "x-status-token": out["status_token"]}
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    good = sign(world.secret("PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode())
    flipped = good[:-1] + ("1" if good[-1] == "0" else "0")  # always a different signature
    for sig, pid in ((flipped, payment.id), ("zz" * 32, payment.id), (good, "pay_OTHER123"),
                     (sign(OTHER_SECRET, f"{out['razorpay_order_id']}|{payment.id}".encode()),
                      payment.id), (sign(world.secret("PRIMARY_WEBHOOK_SECRET"),
                                         f"{out['razorpay_order_id']}|{payment.id}".encode()), payment.id)):
        r = client.post(url, json={"razorpay_payment_id": pid, "razorpay_signature": sig}, headers=headers)
        assert (r.status_code, r.json()) == (400, {"error": "Invalid payment signature"})
    assert world.razorpay.count("fetch_payment") == 0 and world.repo.applied == []
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good},
                    headers={"x-status-token": out["status_token"]})
    assert r.status_code == 403  # confirm needs the trusted Origin
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good}, headers=ORIGIN)
    assert r.status_code == 404  # and the status token
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good, "x": 1},
                    headers=headers)
    assert r.status_code == 422
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good}, headers=headers)
    assert r.json()["payment_status"] == "success"
    assert world.repo.applied == [("don-1", "captured", payment.id, None)]


def test_confirm_authorized_payment_stays_pending(client, world):
    out = paid_order(client, world)
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000, status="authorized")
    good = sign(world.secret("PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode())
    r = client.post(f"{D}/{out['order_id']}/confirm", json={"razorpay_payment_id": payment.id,
                                                            "razorpay_signature": good},
                    headers={**ORIGIN, "x-status-token": out["status_token"]})
    assert r.json()["payment_status"] == "pending" and world.repo.applied == []


def test_confirm_provider_failure_is_502(client, world):
    out = paid_order(client, world)
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.razorpay.fail["fetch_payment"] = "network"
    good = sign(world.secret("PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode())
    r = client.post(f"{D}/{out['order_id']}/confirm", json={"razorpay_payment_id": payment.id,
                                                            "razorpay_signature": good},
                    headers={**ORIGIN, "x-status-token": out["status_token"]})
    assert (r.status_code, r.json()) == (502, {"error": "Could not verify the payment. Please try again."})
    assert world.repo.applied == []


def test_confirm_on_an_already_paid_order_checks_the_signature_first(client, world, caplog):
    """S-1: the webhook completed the order first; confirm still verifies the handler signature before answering."""
    out = paid_order(client, world)
    url = f"{D}/{out['order_id']}/confirm"
    headers = {**ORIGIN, "x-status-token": out["status_token"]}
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.repo.rows[out["order_id"]].update(payment_status="success", provider_payment_id=payment.id)
    good = sign(world.secret("PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode())
    flipped = good[:-1] + ("1" if good[-1] == "0" else "0")
    for sig, pid in ((flipped, payment.id), ("0" * 64, payment.id), (good, "pay_OTHER123"), (good, "not-a-payment"),
                     (sign(world.secret("PRIMARY_WEBHOOK_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode()),
                      payment.id)):
        r = client.post(url, json={"razorpay_payment_id": pid, "razorpay_signature": sig}, headers=headers)
        assert (r.status_code, r.json()) == (400, {"error": "Invalid payment signature"})
    security = [r.getMessage() for r in caplog.records if r.name == "hyperchat.security"]
    assert security.count("payment_confirm_rejected") == 5
    # the status token and the trusted Origin still come first: a wrong token is 404, not a signature verdict
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": "0" * 64},
                    headers={**ORIGIN, "x-status-token": "0" * 64})
    assert r.status_code == 404
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good},
                    headers={"x-status-token": out["status_token"]})
    assert r.status_code == 403
    for _ in range(2):  # a valid repeat: the stored status, no Razorpay call, no write
        r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good}, headers=headers)
        assert (r.status_code, r.json()) == (200, {"order_id": out["order_id"], "payment_status": "success",
                                                   "amount": 100.0, "currency": "INR"})
    assert world.razorpay.count("fetch_payment") == 0 and world.repo.applied == []


def test_confirm_on_a_failed_order_checks_the_signature_then_reverifies(client, world):
    out = paid_order(client, world)
    url = f"{D}/{out['order_id']}/confirm"
    headers = {**ORIGIN, "x-status-token": out["status_token"]}
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000, status="failed")
    world.repo.rows[out["order_id"]]["payment_status"] = "failed"
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": "0" * 64}, headers=headers)
    assert r.status_code == 400 and world.razorpay.count("fetch_payment") == 0 and world.repo.applied == []
    good = sign(world.secret("PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode())
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good}, headers=headers)
    assert r.json()["payment_status"] == "failed"
    assert world.razorpay.count("fetch_payment") == 1 and world.repo.applied == [("don-1", "failed", None, None)]


def test_confirm_on_a_paid_order_of_an_unconfigured_account_is_503(client, world):
    """Compatibility note: without the account's key secret the signature cannot be checked, so even an
    already-paid order answers 503 (before S-1 it answered 200 without checking anything)."""
    out = paid_order(client, world)
    world.repo.rows[out["order_id"]].update(payment_status="success", account="secondary")
    r = client.post(f"{D}/{out['order_id']}/confirm", json={"razorpay_payment_id": "pay_TESTabc",
                                                            "razorpay_signature": "0" * 64},
                    headers={**ORIGIN, "x-status-token": out["status_token"]})
    assert (r.status_code, r.json()) == (503, {"error": "Payment verification unavailable"})


# ── webhook ─────────────────────────────────────────────────────────────────

def post_webhook(client, raw: bytes, secret: str | None, event_id="authtest-evt-1", **headers):
    h = {"content-type": "application/json", **headers}
    if secret is not None:
        h["x-razorpay-signature"] = sign(secret, raw)
    if event_id:
        h["x-razorpay-event-id"] = event_id
    return client.post(W, content=raw, headers=h)


def test_webhook_signature_required_and_checked_before_parsing(client, world):
    out = paid_order(client, world)
    raw = webhook_body("payment.captured", out["razorpay_order_id"], "pay_TESTabc", 10000)
    for secret in (None, "TEST-ONLY-not-ours", world.secret("PRIMARY_KEY_SECRET")):
        r = post_webhook(client, raw, secret)
        assert (r.status_code, r.json()) == (401, {"error": "Invalid signature"})
    tampered = raw.replace(b"10000", b"10001")
    r = client.post(W, content=tampered, headers={"x-razorpay-signature": sign(world.secret("PRIMARY_WEBHOOK_SECRET"),
                                                                                raw)})
    assert r.status_code == 401
    r = client.post(W, content=b"{not json", headers={"x-razorpay-signature": "0" * 64})
    assert r.status_code == 401  # unsigned garbage is never parsed
    assert world.repo.events == [] and world.repo.applied == [] and world.razorpay.count("fetch_payment") == 0


def test_webhook_size_cap_before_anything(client, world):
    raw = b"{" + b" " * (64 * 1024) + b"}"
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert (r.status_code, r.json()) == (413, {"error": "Payload too large"})
    r = client.post(W, content=b"{}", headers={"content-length": "999999999"})
    assert r.status_code == 413


def test_webhook_needs_no_origin_and_signed_garbage_is_400(client, world):
    secret = world.secret("PRIMARY_WEBHOOK_SECRET")
    r = post_webhook(client, b"[1, 2", secret, origin="https://evil.invalid")
    assert (r.status_code, r.json()) == (400, {"error": "Malformed payload"})
    r = post_webhook(client, b"[1, 2]", secret)
    assert r.status_code == 400 and world.repo.events == []


def test_webhook_other_events_are_acknowledged(client, world):
    raw = b'{"event": "order.paid", "payload": {}}'
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert (r.status_code, r.json()) == (200, {"status": "ignored"})
    assert world.repo.events == [("authtest-evt-1", "ignored", None)]


def test_integrity_events_without_a_usable_entity_are_no_order(client, world):
    """C1 (0029): refunds and disputes are integrity evidence; one without a usable payment id or reference is
    recorded like a payment event without ids (no_order), never as evidence."""
    raw = b'{"event": "refund.processed", "payload": {}}'
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert (r.status_code, r.json()) == (200, {"status": "no_order"})
    assert world.repo.events == [("authtest-evt-1", "no_order", None)]


def test_webhook_unknown_order_and_wrong_account(client, world):
    secret = world.secret("PRIMARY_WEBHOOK_SECRET")
    raw = webhook_body("payment.captured", "order_NOTOURS1", "pay_TESTabc", 10000)
    assert post_webhook(client, raw, secret).json() == {"status": "unknown_order"}
    out = paid_order(client, world)  # a primary-account order...
    raw = webhook_body("payment.captured", out["razorpay_order_id"], "pay_TESTabc", 10000)
    r = post_webhook(client, raw, OTHER_SECRET, event_id="authtest-evt-2")
    assert (r.status_code, r.json()) == (401, {"error": "Invalid signature"})  # ...signed by no account of ours
    assert world.repo.applied == [] and world.razorpay.count("fetch_payment") == 0


def test_money_captured_on_an_unknown_order_is_alerted_once_never_applied(client, world):
    """A late-approved payment on an order V2 has no donation for (a legacy order created before the freeze, same
    Razorpay account, auto-capture): recorded as unknown_order, nothing applied or fetched, ONE refund alert with the
    payment id, order id, amount, currency and account; payment.authorized + payment.captured + a redelivery under a
    new event id stay one alert."""
    secret = world.secret("PRIMARY_WEBHOOK_SECRET")
    for n, event in enumerate(("payment.authorized", "payment.captured", "payment.captured")):
        raw = webhook_body(event, "order_LEGACYlate1", "pay_TESTlate1", 25000, status="authorized" if n == 0
                           else "captured")
        assert post_webhook(client, raw, secret, event_id=f"authtest-late-{n}").json() == {"status": "unknown_order"}
    assert world.alerts.captures == [{"payment_id": "pay_TESTlate1", "order_id": "order_LEGACYlate1",
                                      "account": "primary", "event_type": "payment.authorized",
                                      "amount_paise": 25000, "currency": "INR", "donation_id": None}]
    assert [e[1] for e in world.repo.events] == ["unknown_order"] * 3
    assert world.repo.applied == [] and world.razorpay.count("fetch_payment") == 0
    raw = webhook_body("payment.failed", "order_LEGACYlate2", "pay_TESTlate2", 100, status="failed")
    assert post_webhook(client, raw, secret, event_id="authtest-late-f").json() == {"status": "unknown_order"}
    assert len(world.alerts.captures) == 1  # a failed payment moved no money: no alert


def test_an_alert_that_cannot_be_recorded_answers_502_so_razorpay_redelivers(client, world):
    world.alerts.fail = True
    raw = webhook_body("payment.captured", "order_LEGACYlate3", "pay_TESTlate3", 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id="authtest-late-x")
    assert r.status_code == 502 and world.repo.events == []  # not marked seen: the redelivery is processed
    world.alerts.fail = False
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id="authtest-late-x")
    assert r.json() == {"status": "unknown_order"} and len(world.alerts.captures) == 1


def test_webhook_captured_is_verified_server_side(client, world):
    out = paid_order(client, world)
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    raw = webhook_body("payment.captured", out["razorpay_order_id"], payment.id, 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert (r.status_code, r.json()) == (200, {"status": "completed"})
    assert world.razorpay.calls[-1] == ("fetch_payment", "primary", payment.id)
    assert world.repo.applied == [("don-1", "captured", payment.id, "authtest-evt-1")]


def duplicate_events(caplog) -> list[str]:
    return [getattr(r, "order_id", None) for r in caplog.records
            if r.name == "hyperchat.security" and r.getMessage() == "payment_duplicate_capture"]


def test_g3_a_second_captured_payment_on_a_paid_order_is_flagged_never_credited(client, world, caplog):
    """G3 via the webhook: the order was paid with payment A; a captured webhook for payment B answers already_paid
    (no credit, same answer as before) and logs payment_duplicate_capture once. A redelivered A logs nothing."""
    out = paid_order(client, world)
    first = world.razorpay.captured(out["razorpay_order_id"], 10000)
    second = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.repo.paid_with["don-1"] = first.id
    raw = webhook_body("payment.captured", out["razorpay_order_id"], first.id, 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id="authtest-evt-a")
    assert r.json() == {"status": "already_paid"} and duplicate_events(caplog) == []
    raw = webhook_body("payment.captured", out["razorpay_order_id"], second.id, 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id="authtest-evt-b")
    assert (r.status_code, r.json()) == (200, {"status": "already_paid"})
    assert duplicate_events(caplog) == [out["order_id"]]


def test_g3_poll_and_confirm_flag_another_payment_but_not_the_same_one(client, world, caplog):
    """The poll and confirm paths race a webhook that completed the order: the same payment is quiet, another one is
    a duplicate capture. Answers are unchanged (success)."""
    out = paid_order(client, world)
    token = {"x-status-token": out["status_token"]}
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.repo.paid_with["don-1"] = payment.id
    assert client.get(f"{D}/{out['order_id']}/status", headers=token).json()["payment_status"] == "success"
    good = sign(world.secret("PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode())
    r = client.post(f"{D}/{out['order_id']}/confirm", json={"razorpay_payment_id": payment.id, "razorpay_signature": good},
                    headers={**ORIGIN, **token})
    assert r.json()["payment_status"] == "success" and duplicate_events(caplog) == []
    world.repo.paid_with["don-1"] = "pay_TESTstoredelse"
    world.clock[0] += 10_000
    world.limiter.counts.clear()  # past the 5 s poll cooldown
    assert client.get(f"{D}/{out['order_id']}/status", headers=token).json()["payment_status"] == "success"
    r = client.post(f"{D}/{out['order_id']}/confirm", json={"razorpay_payment_id": payment.id, "razorpay_signature": good},
                    headers={**ORIGIN, **token})
    assert r.json()["payment_status"] == "success" and duplicate_events(caplog) == [out["order_id"]] * 2


@pytest.mark.parametrize("reason", ["network", "auth", "bad_response"])
def test_webhook_provider_errors_are_502_for_redelivery(client, world, reason):
    out = paid_order(client, world)
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.razorpay.fail["fetch_payment"] = reason
    raw = webhook_body("payment.captured", out["razorpay_order_id"], payment.id, 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert (r.status_code, r.json()) == (502, {"error": "Payment verification unavailable"})
    assert world.repo.applied == [] and world.repo.events == []  # nothing recorded: the retry is processed


def test_webhook_payment_unknown_to_razorpay_is_a_mismatch(client, world):
    out = paid_order(client, world)
    raw = webhook_body("payment.captured", out["razorpay_order_id"], "pay_TESTnotthere", 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert r.json() == {"status": "failed"}
    assert world.repo.applied == [("don-1", "payment_not_found", None, "authtest-evt-1")]


def test_webhook_event_id_fallback_and_preflight(client, world):
    raw = b'{"event": "order.paid"}'
    post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id=None)
    assert world.repo.events[-1][0] == "sha256:" + hashlib.sha256(raw).hexdigest()
    post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id="../../etc")
    assert world.repo.events[-1][0].startswith("sha256:")
    r = client.options(f"{D}/x/status", headers={"origin": FRONT, "access-control-request-method": "GET",
                                                 "access-control-request-headers": "x-status-token"})
    assert r.status_code == 200 and "x-status-token" in r.headers["access-control-allow-headers"]
    assert r.headers["access-control-allow-origin"] == FRONT


def test_routes_unavailable_without_service(client):
    del client.app.state.payments
    assert checkout(client).status_code == 503
    assert client.post(W, content=b"{}").json() == {"error": "Payments are not available"}
