"""Phase 7 payments API through the real app (create_app, routers, CORS, error handlers) with in-process
fakes for the database-backed parts (creator rows behind the real PublicService, the payment repository,
the rate limiter), R2 (in-memory) and Razorpay (scripted). tests/payments/test_payments_db.py repeats the
flows on PostgreSQL, including the completion transaction, idempotency and concurrency."""

import asyncio
import hashlib
import logging
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.audio import moderation
from app.core.config import Settings
from app.core.errors import ApiError
from app.core.logging import JsonFormatter
from app.payments.accounts import AccountHealth, PaymentAccounts
from app.payments.attempts import ATTEMPT_FIELDS
from app.payments.razorpay import signature_matches
from app.payments.service import NOT_CONTINUED, ON_HOLD, UNAVAILABLE, PaymentService
from app.payments.stripe import Session, SessionState, StaticCountry
from app.public.exchange_rates import BUILT_IN, Rates
from app.public.service import PublicService
from app.security.media_ids import MediaIds
from app.security.nonce_store import InMemoryNonceStore
from app.soundboard.library import HypersoundLibrary, buyable_sounds
from app.soundboard.models import PlayRequest
from app.soundboard.playback import PlaybackService
from app.storage.memory import InMemoryObjectStore, StoredObject
from app.uploads.service import PublicCreators, UploadService
from tests.payments.fakes import (
    OTHER_SECRET,
    PAYER_CONTACT,
    PAYER_EMAIL,
    FakeRazorpay,
    razorpay_env,
    sign,
    webhook_body,
)
from tests.uploads.test_media import GIF
from tests.uploads.test_uploads_api import REAL_VOICE

P = "/api/v1/public/streamers"
D = "/api/v1/public/donations"
W = "/api/v1/webhooks/razorpay"
FRONT = "https://app.hyperchat.test"  # reserved (RFC 6761): never a real site
ORIGIN = {"origin": FRONT}
HEX = "b" * 32
BASE = "https://media.example.test"
VOICE = f"voice-messages/creator-a_1800000000000_{HEX}.webm"
MEDIA = f"donation-media/creator-a_1800000000000_{HEX}.gif"
ID_SECRET = SecretStr("TEST-ONLY-media-ids")
IDS = MediaIds(ID_SECRET)
LEAKS = re.compile(r"Traceback|File \"|site-packages|psycopg|SELECT |INSERT |/opt/|/etc/|TEST-ONLY|rzp_test_|"
                   r"x-amz|Signature=|payer\.secret|9999012345", re.I)


class FakePublicRepo:
    def __init__(self) -> None:
        base = dict(status="active", media_upload_enabled=True, media_max_file_size_mb=Decimal("10"),
                    hypersound_enabled=True, ai_sfx_enabled=True, ai_music_enabled=True,  # migration 0047
                    soundboard_enabled=False,  # the Custom Soundboard is not usable unless a test says so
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
        self.slots: tuple[list[dict], list[dict]] = ([], [])  # (platform slots, the creator's rows)
        self.kyc_state = "draft"
        self.tiers = {"id-a": [(150, 10), (300, 20)]}
        # a fetched, fresh rate row by default (id + today); tests that need the pre-first-fetch built-in set BUILT_IN
        self.rates = Rates({**BUILT_IN.to_inr}, id=1, rate_date=date.today())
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

    async def soundboard_slots(self, slug):
        return self.slots


class FakePaymentRepo:
    def __init__(self) -> None:
        self.settings = {sid: {"order_prefix": f"{sid}_rp_", "razorpay_account": account, "health_status": None,
                               "health_on_hold": None, "health_checked_at": None}
                         for sid, account in (("id-a", "primary"), ("id-n", "primary"), ("id-x", None))}
        self.health: list[tuple] = []
        self.donations: list[dict] = []
        self.rows: dict[str, dict] = {}
        self.events: list[tuple] = []  # what a committed receive recorded
        self.received: list[tuple] = []  # (event id, moderation hint) of every receive call
        self.results: list[dict] = []  # the definer's scripted answers, in order (default: ignored)
        self.webhook_secret: str | None = None  # the database's secret (0052); None: not configured
        self.ai_recent: dict[tuple, tuple] = {}
        self.vaani_creators = frozenset()
        self.viewer = {"required": False, "viewer_version": None, "viewer_sha256": None}  # 0092: switch off

    async def viewer_terms(self):  # migration 0092: the switch and the current Viewer Interaction Terms
        return dict(self.viewer)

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
            "account": row["payment_account"], "streamer_slug": "creator-a", "created_at": datetime.now(UTC),
            "moderation_status": "pending", "payment_provider": row.get("payment_provider", "razorpay")}
        return self.rows[row["order_id"]]["id"]

    async def by_order_id(self, order_id):
        return self.rows.get(order_id)

    async def by_provider_order(self, razorpay_order_id):
        return next((r for r in self.rows.values() if r["provider_order_id"] == razorpay_order_id), None)

    async def signers(self, body, signature):  # 0052's signer over the database's secret
        if self.webhook_secret is None:
            return None
        return ["primary"] if signature_matches(self.webhook_secret, body, signature) else []

    async def moderation_facts(self, donation_id):  # a plain text donation of a creator without approval
        return {"has_voice": False, "has_hypersound": False, "has_media": False, "message": None,
                "streamer_slug": "creator-a", "text_approval_required": False, "voice_approval_required": True,
                "media_approval_required": True}

    async def receive(self, body, signature, event_id, received_at, moderation):
        """The receive definer, scripted (its SQL, the refund alert included, runs in test_payments_db)."""
        self.received.append((event_id, moderation))
        result = dict(self.results.pop(0)) if self.results else {"result": "ignored", "outcome": "ignored"}
        self.events.append((event_id, result.get("outcome")))
        return result


class FakeLimiter:
    def __init__(self) -> None:
        self.counts: Counter = Counter()
        self.calls: list[tuple] = []

    async def hit_rate_limit(self, key, bucket, limit, window_seconds):
        self.calls.append((key, bucket, limit, window_seconds))
        self.counts[(key, bucket)] += 1
        return self.counts[(key, bucket)] <= limit

    async def count_rate_limit(self, key, bucket, window_seconds, amount=1):
        self.counts[(key, bucket)] += amount
        return self.counts[(key, bucket)]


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
        self.repo.webhook_secret = self.secret("PRIMARY_WEBHOOK_SECRET")

    def service(self, *, store="default") -> PaymentService:
        store = self.store if store == "default" else store
        return PaymentService(public=PublicService(self.public_repo), repo=self.repo,
                              accounts=PaymentAccounts.from_settings(self.settings), client=self.razorpay,
                              health=AccountHealth(self.razorpay), library=HypersoundLibrary(store, ID_SECRET), store=store,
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
    app = create_app()  # replaces the root handlers, so the capture comes after it
    logging.getLogger().addHandler(capture)
    try:
        with TestClient(app, base_url="https://testserver") as c:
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
        self.formatted: list[str] = []  # as journald gets them

    def emit(self, record) -> None:
        self.records.append(str(record.__dict__))
        self.formatted.append(JsonFormatter().format(record))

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

@pytest.mark.parametrize("origin", [None, "https://evil.invalid", "null", "https://app.hyperchat.test.evil.invalid",
                                    "http://app.hyperchat.test"])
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


def board_world(world) -> dict:
    """creator-a with a usable Custom Soundboard over five library sounds; one more (Loose) has no slot."""
    url = {}
    for name in ("Shown", "Hidden", "Replaced", "Unplaced", "Loose"):
        world.store.seed_library(f"hypersounds/{name}.mp3")
        url[name] = world.store.public_url(f"hypersounds/{name}.mp3")
    url["custom"] = f"{BASE}/soundboards/creator-a/{HEX}.mp3"
    url["override"] = f"{BASE}/soundboards/creator-a/{'c' * 32}.mp3"

    def platform(i, name):
        return {"id": f"p{i}", "display_name": name, "audio_url": url[name], "audio_key": f"hypersounds/{name}.mp3",
                "image_url": None, "default_order_index": i}

    def own(i, platform_slot_id, visible, audio_url=None):
        return {"id": f"s{i}", "platform_slot_id": platform_slot_id, "is_visible": visible, "order_index": i,
                "display_name": None, "audio_url": audio_url,
                "audio_key": audio_url and audio_url.removeprefix(BASE + "/"), "image_url": None}

    world.public_repo.rows["creator-a"]["soundboard_enabled"] = True
    # Unplaced: a platform slot the creator has no row for is still on the public board (merge's rule)
    world.public_repo.slots = (
        [platform(0, "Shown"), platform(1, "Hidden"), platform(2, "Replaced"), platform(3, "Unplaced")],
        [own(0, "p0", True), own(1, "p1", False), own(2, "p2", True, url["override"]),
         own(3, None, True, url["custom"])])
    return url


@pytest.mark.parametrize("name", ["Shown", "Unplaced"])
def test_a_usable_board_sells_its_visible_library_sounds(client, world, name):
    url = board_world(world)[name]
    assert checkout(client, amount=30, hypersound_url=url).status_code == 201
    assert world.repo.donations[-1]["hypersound_url"] == url


@pytest.mark.parametrize("name", ["Hidden", "Loose", "Replaced", "override", "custom"])
def test_a_usable_board_refuses_everything_else_before_any_order(client, world, name):
    """Hidden, not on the board, or replaced by the creator; and (until Phase B) the creator's own audio, which OBS
    would not play."""
    r = checkout(client, amount=30, hypersound_url=board_world(world)[name])
    assert (r.status_code, r.json()) == (400, {"error": "Invalid HyperSound"})
    assert world.razorpay.calls == [] and world.repo.donations == []


def test_without_a_usable_board_the_whole_library_is_sold(client, world):
    url = board_world(world)
    world.public_repo.rows["creator-a"]["soundboard_enabled"] = False  # old hidden rows do not apply
    for name in ("Shown", "Hidden", "Loose"):
        assert checkout(client, amount=30, hypersound_url=url[name]).status_code == 201


OLD = "https://old-media.example.test"  # the public base the slot rows were stored under


def stored_under_the_old_base(world) -> None:
    for row in (*world.public_repo.slots[0], *world.public_repo.slots[1]):
        row["audio_url"] = row["audio_url"] and row["audio_url"].replace(BASE, OLD)


def test_sounds_are_compared_by_object_key_so_a_base_url_change_keeps_the_board(client, world):
    """Slot rows keep the old base; the library answers with the new one. Either form of a shown sound is bought and
    the donation records the current URL; a hidden one is refused in both forms."""
    url = board_world(world)
    stored_under_the_old_base(world)
    for sent in (url["Shown"].replace(BASE, OLD), url["Shown"]):
        assert checkout(client, amount=30, hypersound_url=sent).status_code == 201
        assert world.repo.donations[-1]["hypersound_url"] == url["Shown"]
    for sent in (url["Hidden"].replace(BASE, OLD), url["Hidden"], url["Loose"].replace(BASE, OLD),
                 url["Shown"].replace(BASE, "https://evil.invalid")):
        r = checkout(client, amount=30, hypersound_url=sent)
        assert (r.status_code, r.json()) == (400, {"error": "Invalid HyperSound"})
    assert len(world.repo.donations) == 2


@pytest.mark.parametrize("key", ["hypersounds/Hidden.mp3", "hypersounds/Gone.mp3", "Shown.mp3", None])
def test_a_slot_whose_key_is_not_its_own_library_object_is_not_sold(client, world, key):
    url = board_world(world)["Shown"]
    world.public_repo.slots[0][0]["audio_key"] = key
    r = checkout(client, amount=30, hypersound_url=url)
    assert (r.status_code, r.json()) == (400, {"error": "Invalid HyperSound"})
    assert world.repo.donations == []


def test_a_slot_url_stored_unencoded_still_names_its_key(client, world):
    """Seeded and imported rows can hold a literal space where the library answers %20."""
    sound = "hypersounds/Jett Revive me.mp3"
    world.store.seed_library(sound)
    stored, current = f"{OLD}/{sound}", world.store.public_url(sound)
    world.public_repo.rows["creator-a"]["soundboard_enabled"] = True
    world.public_repo.slots = ([{"id": "p0", "display_name": "Jett", "audio_url": stored, "audio_key": sound,
                                 "image_url": None, "default_order_index": 0}], [])
    for sent in (stored, current):
        assert checkout(client, amount=30, hypersound_url=sent).status_code == 201
        assert world.repo.donations[-1]["hypersound_url"] == current and "%20" in current


# ── checkout: attachments by identifier (app.security.media_ids) ────────────

def refused(world, r, error: str) -> None:
    assert (r.status_code, r.json()) == (400, {"error": error})
    assert world.razorpay.calls == [] and world.repo.donations == []  # before any order or donation exists


def test_a_sound_id_and_the_url_store_the_same_server_built_location(client, world):
    url = world.store.public_url("hypersounds/Air Horn.mp3")
    for kw in ({"sound_id": IDS.sound_id("hypersounds/Air Horn.mp3")}, {"hypersound_url": url}):
        assert checkout(client, amount=30, **kw).status_code == 201
        assert world.repo.donations[-1]["hypersound_url"] == url


@pytest.mark.parametrize("name, sold", [("Shown", True), ("Unplaced", True), ("Hidden", False), ("Loose", False),
                                        ("Replaced", False), ("override", False), ("custom", False)])
def test_a_sound_id_buys_only_what_the_board_shows_now(client, world, name, sold):
    """The identifier of a hidden, replaced or unlisted sound is genuine, and still refused: it proves nothing."""
    url = board_world(world)[name]
    r = checkout(client, amount=30, sound_id=IDS.sound_id(url.removeprefix(BASE + "/")))
    if sold:
        assert r.status_code == 201 and world.repo.donations[-1]["hypersound_url"] == url
    else:
        refused(world, r, "Invalid HyperSound")


def test_a_sound_replaced_while_the_page_was_open_is_refused_not_swapped(client, world):
    url = board_world(world)
    old = IDS.sound_id("hypersounds/Shown.mp3")
    world.public_repo.slots[0][0].update(audio_url=url["Loose"], audio_key="hypersounds/Loose.mp3")
    refused(world, checkout(client, amount=30, sound_id=old), "Invalid HyperSound")
    assert checkout(client, amount=30, sound_id=IDS.sound_id("hypersounds/Loose.mp3")).status_code == 201


@pytest.mark.parametrize("bad", ["x", "0" * 32, "hypersounds/Air Horn.mp3", "p0",
                                 f"{BASE}/hypersounds/Air%20Horn.mp3"])
def test_an_invented_sound_id_is_refused(client, world, bad):
    refused(world, checkout(client, amount=30, sound_id=bad), "Invalid HyperSound")


def test_a_sound_id_needs_the_hypersound_switch(client, world):
    world.public_repo.rows["creator-a"]["hypersound_enabled"] = False
    r = checkout(client, amount=30, sound_id=IDS.sound_id("hypersounds/Air Horn.mp3"))
    assert r.status_code == 403 and world.razorpay.calls == []


UPLOADS = {"voice": ("webm", 150, "voice_upload_id", "voice_message_url", "Invalid voice message"),
           "media": ("gif", 100, "media_upload_id", "media_url", "Invalid media")}


def seed_upload(world, kind: str, slug: str = "creator-a", at: int = 1_800_000_000_000) -> tuple[str, str]:
    upload_id, key = IDS.new_upload(kind, slug, at, UPLOADS[kind][0])
    (seed_voice if kind == "voice" else seed_media)(world, key)
    return upload_id, key


@pytest.mark.parametrize("kind", ["voice", "media"])
def test_an_upload_id_and_the_url_store_the_same_server_built_location(client, world, kind):
    _, amount, field, column, _ = UPLOADS[kind]
    upload_id, key = seed_upload(world, kind)
    for kw in ({field: upload_id}, {column: f"{BASE}/{key}"}):
        assert checkout(client, amount=amount, **kw).status_code == 201
        assert world.repo.donations[-1][column] == f"{BASE}/{key}"
    assert world.repo.donations[-2]["media_type"] == ("gif" if kind == "media" else None)


@pytest.mark.parametrize("kind", ["voice", "media"])
def test_an_upload_id_is_refused_for_another_creator_kind_or_age_before_any_order(client, world, kind):
    _, amount, field, _, invalid = UPLOADS[kind]
    foreign, _ = seed_upload(world, kind, slug="no-media")
    refused(world, checkout(client, amount=amount, **{field: foreign}), "Attachment not found")
    other_kind, _ = seed_upload(world, "media" if kind == "voice" else "voice")
    refused(world, checkout(client, amount=amount, **{field: other_kind}), invalid)
    old, _ = seed_upload(world, kind, at=world.clock[0] - 23 * 3600 * 1000 - 1)
    refused(world, checkout(client, amount=amount, **{field: old}),
            "This upload has expired. Please upload the file again.")
    good, key = seed_upload(world, kind)
    for bad in ("x", key[:64], BASE, good + "x"):
        refused(world, checkout(client, amount=amount, **{field: bad}), invalid)


def test_a_media_upload_id_needs_the_creator_switch(client, world):
    upload_id, _ = seed_upload(world, "media", slug="no-media")
    r = checkout(client, slug="no-media", amount=100, media_upload_id=upload_id)
    assert r.status_code == 403 and world.razorpay.calls == []


def test_an_identifier_never_travels_with_another_attachment(client, world):
    """Not even with the URL of the same file: the server never chooses between two files."""
    voice, voice_key = seed_upload(world, "voice")
    media, media_key = seed_upload(world, "media")
    sound, sound_url = IDS.sound_id("hypersounds/Air Horn.mp3"), world.store.public_url("hypersounds/Air Horn.mp3")
    for kw in ({"sound_id": sound, "hypersound_url": sound_url},
               {"voice_upload_id": voice, "voice_message_url": f"{BASE}/{voice_key}"},
               {"media_upload_id": media, "media_url": f"{BASE}/{media_key}"},
               {"sound_id": sound, "media_upload_id": media},
               {"voice_upload_id": voice, "ai_kind": "sfx", "ai_prompt": "rain"}):
        refused(world, checkout(client, amount=300, **kw), "Only one attachment per donation")


def test_without_a_secret_identifiers_are_refused_and_urls_still_work(client, world):
    client.app.state.payments.library = HypersoundLibrary(world.store)
    voice, key = seed_upload(world, "voice")
    refused(world, checkout(client, amount=30, sound_id=IDS.sound_id("hypersounds/Air Horn.mp3")), "Invalid HyperSound")
    refused(world, checkout(client, amount=150, voice_upload_id=voice), "Invalid voice message")
    assert checkout(client, amount=150, voice_message_url=f"{BASE}/{key}").status_code == 201


def test_the_public_board_says_what_checkout_sells(world):
    """sound_id and buyable against buyable_sounds; a row holding two different files gets no identifier."""
    board_world(world)
    world.public_repo.slots[0][3]["audio_key"] = "hypersounds/Shown.mp3"  # Unplaced's address, Shown's file
    lib = HypersoundLibrary(world.store, ID_SECRET)
    service, creator = PublicService(world.public_repo), world.public_repo.rows["creator-a"]

    async def read():
        return (await service.soundboard("creator-a", lib))[0].sounds, await buyable_sounds(creator, lib, world.public_repo)

    sounds, sold = asyncio.run(read())
    [unplaced] = [s for s in sounds if s.audio_url.endswith("/Unplaced.mp3")]
    assert unplaced.sound_id is None and not unplaced.buyable
    assert {s.sound_id for s in sounds if s.buyable} == {IDS.sound_id(k) for k in sold.values()} != set()
    own = [s for s in sounds if "/soundboards/" in s.audio_url]
    assert len(own) == 2 and all(s.sound_id and not s.buyable for s in own)  # the creator's own sounds: not sold yet

    creator["hypersound_enabled"] = False
    assert not any(s.buyable for s in asyncio.run(read())[0])
    creator["hypersound_enabled"] = True
    broken = HypersoundLibrary(world.store, ID_SECRET)
    world.store.fail_with, world.store.fail_ops = "r2_InternalError", {"list"}
    listed, complete = asyncio.run(service.soundboard("creator-a", broken))  # the list answers, nothing is buyable
    assert len(listed.sounds) == len(sounds) and not any(s.buyable for s in listed.sounds) and not complete


def test_without_a_secret_no_sound_on_the_public_board_is_buyable(world):
    """Same board, same readable library: only the secret, and so the identifier, is missing."""
    board_world(world)

    def board(library):
        listed, complete = asyncio.run(PublicService(world.public_repo).soundboard("creator-a", library))
        return [(s.sound_id is not None, s.buyable) for s in listed.sounds], complete

    offered, complete = board(HypersoundLibrary(world.store, ID_SECRET))
    assert complete and (True, True) in offered
    assert board(HypersoundLibrary(world.store)) == ([(False, False)] * len(offered), True)


def donor_app(client, world) -> None:
    """Uploads, the public board and checkout in one app, over one store and one secret (as app.main wires them)."""
    public = client.app.state.public = PublicService(world.public_repo)
    client.app.state.hypersounds = client.app.state.payments.library
    client.app.state.uploads = UploadService(
        grant_secret=ID_SECRET, creators=PublicCreators(public), nonces=InMemoryNonceStore(), limiter=world.limiter,
        store=world.store, now_ms=lambda: world.clock[0])


def send_upload(client, kind: str) -> dict:
    grant = client.post(f"{P}/creator-a/upload-grant", json={"kind": kind}, headers=ORIGIN).json()["grant"]
    data, content_type = (REAL_VOICE, "audio/webm") if kind == "voice" else (GIF, "image/gif")
    r = client.post(f"{P}/creator-a/uploads/{kind}", content=data,
                    headers={**ORIGIN, "content-type": content_type, "x-upload-grant": grant})
    assert r.status_code == 201, r.text
    return r.json()


def test_what_the_api_answers_can_be_bought_in_the_same_app(client, world):
    """Upload a voice message and a picture, read the board, and buy with exactly the identifiers of those answers."""
    board_world(world)
    donor_app(client, world)
    for kind, (_, amount, field, column, _) in UPLOADS.items():
        sent = send_upload(client, kind)
        r = checkout(client, amount=amount, **{field: sent["upload_id"]})
        assert r.status_code == 201, r.text
        assert world.repo.donations[-1][column] == sent[column]
    board = client.get(f"{P}/creator-a/soundboard").json()["sounds"]
    buyable = [s for s in board if s["buyable"]]
    assert buyable
    for sound in buyable:
        assert checkout(client, amount=30, sound_id=sound["sound_id"]).status_code == 201
        assert world.repo.donations[-1]["hypersound_url"] == sound["audio_url"]


def test_no_identifier_or_address_reaches_the_logs(client, world, caplog):
    """Accepted and refused ones, at checkout, at an upload and at an anonymous preview; every level, every field."""
    caplog.set_level(logging.DEBUG)
    url = board_world(world)
    donor_app(client, world)
    playback = PlaybackService(public=client.app.state.public, soundboard=None, library=client.app.state.hypersounds,
                               store=world.store, repo=None, limiter=world.limiter)
    seen: set[str] = set()

    def buy(status, amount, **kw):
        world.limiter.counts.clear()
        seen.update(kw.values())
        assert checkout(client, amount=amount, **kw).status_code == status

    def preview(allowed, **kw):
        seen.update(kw.values())
        try:
            seen.add(asyncio.run(playback.public_preview("creator-a", PlayRequest(**kw), "testclient"))["url"])
            assert allowed
        except ApiError as exc:
            assert not allowed and exc.status == 404

    for name, sold in (("Shown", True), ("Hidden", False)):
        sound_id = IDS.sound_id(f"hypersounds/{name}.mp3")
        for by_id, by_url in ((sound_id, None), (None, url[name])):
            buy(201 if sold else 400, 30, **({"sound_id": by_id} if by_id else {"hypersound_url": by_url}))
            preview(sold, **({"sound_id": by_id} if by_id else {"sound_url": by_url}))
    for kind, (_, amount, field, column, _) in UPLOADS.items():
        sent = send_upload(client, kind)
        buy(201, amount, **{field: sent["upload_id"]})
        buy(201, amount, **{column: sent[column]})
        for made in (dict(slug="no-media"), dict(at=world.clock[0] - 24 * 3600 * 1000)):  # another creator's; expired
            upload_id, key = seed_upload(world, kind, **made)
            buy(400, amount, **{field: upload_id})
            buy(400, amount, **{column: f"{BASE}/{key}"})
        buy(400, amount, **{field: sent["upload_id"], column: sent[column]})  # both at once
        buy(422, amount, **{field: sent["upload_id"] * 2})  # too long: the framework's refusal

    logged = client.logs.text() + "\n".join(client.logs.formatted)
    assert all(event in logged for event in ("request", "upload_stored", "media_access_rejected"))  # it did listen
    # the whole value, and of an address also its path and its file name
    parts = {p for v in seen for p in (v, v.split("?")[0].removeprefix(BASE + "/"), v.split("?")[0].rsplit("/", 1)[-1])}
    assert sorted(p for p in parts if p in logged) == []


def test_the_public_board_does_not_wait_for_a_storage_that_never_answers(client, world, monkeypatch):
    """The response says no-store then; the next good read is cached as usual."""
    from app.soundboard import library

    board_world(world)
    monkeypatch.setattr(library, "BOARD_WAIT", 0.05)
    good, clock = world.store.list_keys, [0.0]

    async def hang(prefix):
        await asyncio.Event().wait()

    def read():
        r = client.get("/api/v1/public/streamers/creator-a/soundboard")
        assert r.status_code == 200 and r.json()["sounds"]
        return any(s["buyable"] for s in r.json()["sounds"]), r.headers["cache-control"]

    client.app.state.public = PublicService(world.public_repo)
    client.app.state.hypersounds = HypersoundLibrary(world.store, ID_SECRET, clock=lambda: clock[0])
    world.store.list_keys = hang
    assert read() == (False, "no-store")
    client.app.state.hypersounds = HypersoundLibrary(world.store, ID_SECRET, clock=lambda: clock[0])
    world.store.fail_with, world.store.fail_ops, world.store.list_keys = "r2_InternalError", {"list"}, good
    assert read() == (False, "no-store")
    world.store.fail_with = None
    assert read() == (False, "no-store")  # still inside BOARD_RETRY
    clock[0] += library.BOARD_RETRY
    assert read() == (True, "public, max-age=60")


def test_the_board_does_not_override_the_hypersound_switch(client, world):
    url = board_world(world)["Shown"]
    world.public_repo.rows["creator-a"]["hypersound_enabled"] = False
    r = checkout(client, amount=30, hypersound_url=url)
    assert (r.status_code, r.json()) == (403, {"error": "HyperSounds are not enabled for this creator"})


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
    world.public_repo.rates = Rates({**BUILT_IN.to_inr, "USD": Decimal("93.003500")}, id=9, rate_date=date.today())
    r = checkout(client, amount="10", currency="USD")
    assert r.status_code == 201, r.text
    row = world.repo.donations[-1]
    assert (row["amount"], row["currency"], row["amount_inr"]) == (Decimal("10.00"), "USD", Decimal("930.04"))
    assert (row["exchange_rate_inr"], row["exchange_rate_id"]) == (Decimal("93.003500"), 9)
    assert row["amount_inr"] == (row["amount"] * row["exchange_rate_inr"]).quantize(Decimal("0.01"), "ROUND_HALF_UP")
    assert (world.razorpay.orders[-1]["amount"], world.razorpay.orders[-1]["currency"]) == (1000, "USD")
    assert world.public_repo.rate_reads == 1
    world.public_repo.rates = Rates({**BUILT_IN.to_inr, "USD": Decimal("200")}, id=10,  # 40 INR = 0.20 -> 0.5 USD
                                    rate_date=date.today())
    assert checkout(client, amount="0.5", currency="USD").status_code == 201
    world.public_repo.rates = Rates({**BUILT_IN.to_inr, "USD": Decimal("40")}, id=11, rate_date=date.today())  # 1 USD
    assert checkout(client, amount="0.5", currency="USD").json() == {"error": "Text messages require minimum USD 1"}


def test_before_the_first_fetch_a_non_inr_checkout_is_refused_and_inr_still_works(client, world, caplog):
    """SEC (finding 5): with no fetched rate yet (the built-in table, id None), a non-INR checkout is refused with a
    neutral 503 and writes nothing; INR still checks out at rate 1."""
    world.public_repo.rates = BUILT_IN  # id None: no successful rate fetch yet
    r = checkout(client, amount="10", currency="USD")
    assert (r.status_code, r.json()) == (
        503, {"error": "This currency isn't available right now. Please try again later or donate in INR."})
    assert world.razorpay.calls == [] and world.repo.donations == []  # nothing written
    assert _security_reasons(caplog) == ["exchange_rate_stale"]
    assert checkout(client, amount=100).status_code == 201  # INR still checks out (rate 1)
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


def status_json(out, payment_status="pending", state="pending", moderation=None) -> dict:
    """The status / confirm answer: the stored status and the register §F donor state (rules.donor_view)."""
    from app.payments import rules
    return {"order_id": out["order_id"], "payment_status": payment_status, "amount": 100.0, "currency": "INR",
            **rules.donor_view(state, moderation, out["razorpay_order_id"])}


def test_status_token_rules(client, world):
    out = paid_order(client, world)
    url = f"{D}/{out['order_id']}/status"
    ok = client.get(url, headers={"x-status-token": out["status_token"]})
    assert ok.status_code == 200 and ok.headers["cache-control"] == "no-store"
    assert ok.json() == status_json(out)  # Razorpay lists nothing for the order: waiting for the payment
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


def poll(client, world, out):
    world.clock[0] += 10_000
    world.limiter.counts.clear()  # past the 5 s poll cooldown
    r = client.get(f"{D}/{out['order_id']}/status", headers={"x-status-token": out["status_token"]})
    assert r.status_code == 200
    return r.json()


def test_poll_never_completes_or_fails_a_donation_it_only_reports(client, world):
    """0053 (SEC-02): a captured payment seen by the poll is "processing" (then "delayed", then "recovery" by age),
    never paid; a mismatch is not applied either. Only the signed webhook or the recovery changes the donation."""
    out = paid_order(client, world)
    row = world.repo.rows[out["order_id"]]
    world.razorpay.captured(out["razorpay_order_id"], 10000)
    assert poll(client, world, out) == status_json(out, state="processing")
    row["created_at"] = datetime.now(UTC) - timedelta(minutes=3)
    assert poll(client, world, out)["state"] == "delayed"
    row["created_at"] = datetime.now(UTC) - timedelta(minutes=16)
    assert poll(client, world, out) == status_json(out, state="recovery")
    world.razorpay.captured(out["razorpay_order_id"], 9999)  # a mismatched capture is not applied as failed
    assert poll(client, world, out)["payment_status"] == "pending"
    assert world.repo.received == [] and row["payment_status"] == "pending"


@pytest.mark.parametrize("listed, stored, state", [
    ((), "pending", "pending"), (("failed",), "pending", "pending"), (("created",), "pending", "pending"),
    (("authorized",), "pending", "processing"), (("captured",), "failed", "processing"),
    (("authorized",), "failed", "processing"), (("failed",), "failed", "unsuccessful"), ((), "failed", "unsuccessful"),
])
def test_unsuccessful_only_when_razorpay_lists_no_captured_or_authorized_payment(client, world, listed, stored, state):
    """Register §F / test 38 / test 40: "unsuccessful" (the only state offering a new payment) needs a failed donation
    AND an authoritative lookup with no captured or authorized payment; otherwise the donor is told not to pay again."""
    out = paid_order(client, world)
    world.repo.rows[out["order_id"]]["payment_status"] = stored
    for status in listed:
        world.razorpay.captured(out["razorpay_order_id"], 10000, status=status)
    got = poll(client, world, out)
    assert (got["state"], got["can_retry"]) == (state, state == "unsuccessful")


def test_a_failed_lookup_or_cooldown_never_says_unsuccessful(client, world):
    out = paid_order(client, world)
    world.repo.rows[out["order_id"]]["payment_status"] = "failed"
    world.razorpay.fail["order_payments"] = "network"
    got = poll(client, world, out)
    assert (got["state"], got["can_retry"]) == ("uncertain", False)
    assert out["razorpay_order_id"] in got["message"]  # the reference is Razorpay's order id, already the donor's
    del world.razorpay.fail["order_payments"]
    r = client.get(f"{D}/{out['order_id']}/status", headers={"x-status-token": out["status_token"]})  # cooldown
    assert r.json()["state"] == "uncertain"


def test_a_paid_donation_is_confirmed_from_the_database_alone(client, world):
    out = paid_order(client, world)
    row = world.repo.rows[out["order_id"]]
    for moderation, key in (("auto_approved", "confirmed_sent"), ("approved", "confirmed_sent"),
                            ("pending", "confirmed_waiting"), ("rejected", "confirmed")):
        row.update(payment_status="success", moderation_status=moderation)
        got = poll(client, world, out)
        assert (got["state"], got["can_retry"]) == ("confirmed", False)
        from app.payments import rules
        assert got["message"] == rules.DONOR_COPY[key]
    assert world.razorpay.count("order_payments") == 0


def test_donor_copy_never_promises_a_refund_a_timeline_or_a_safe_outcome():
    """Register §F (owner 2026-11-29): no automatic-refund promise, no working-day or minute timeline, no "not
    charged" or "safe" claim, and the exact owner wording for unsuccessful and recovery."""
    from app.payments import rules
    copy = rules.DONOR_COPY
    assert copy["unsuccessful"] == ("We couldn't confirm this payment. If your account was charged, please check its "
                                    "status or contact support before trying again.")
    assert copy["recovery"] == ("Our team is checking this payment with Razorpay. Please don't pay again yet. We'll "
                                "update the status once verification is complete.")
    banned = re.compile(r"refund|returned|working day|\d|minute|hour|second|not charged|safe|guarantee|shortly",
                        re.I)
    assert [k for k, text in copy.items() if banned.search(text.replace("{reference}", ""))] == []
    assert {k for k in copy if "pay again" in copy[k]} == {"processing", "delayed", "recovery", "uncertain"}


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
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good},
                    headers={"x-status-token": out["status_token"]})
    assert r.status_code == 403  # confirm needs the trusted Origin
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good}, headers=ORIGIN)
    assert r.status_code == 404  # and the status token
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good, "x": 1},
                    headers=headers)
    assert r.status_code == 422
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good}, headers=headers)
    assert r.json() == status_json(out, state="processing")  # 0053: reported, never completed here
    assert world.razorpay.count("fetch_payment") == 0 and world.repo.received == []


def test_confirm_on_an_already_paid_order_checks_the_signature_first(client, world, caplog):
    """S-1: the webhook completed the order first; confirm still verifies the handler signature before answering."""
    out = paid_order(client, world)
    url = f"{D}/{out['order_id']}/confirm"
    headers = {**ORIGIN, "x-status-token": out["status_token"]}
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.repo.rows[out["order_id"]].update(payment_status="success", provider_payment_id=payment.id,
                                            moderation_status="auto_approved")
    good = sign(world.secret("PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode())
    flipped = good[:-1] + ("1" if good[-1] == "0" else "0")
    for sig, pid in ((flipped, payment.id), ("0" * 64, payment.id), (good, "pay_OTHER123"), (good, "not-a-payment"),
                     (sign(world.secret("PRIMARY_WEBHOOK_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode()),
                      payment.id)):
        r = client.post(url, json={"razorpay_payment_id": pid, "razorpay_signature": sig}, headers=headers)
        assert (r.status_code, r.json()) == (400, {"error": "Invalid payment signature"})
    security = [r.getMessage() for r in caplog.records if r.name == "hyperchat.security"]
    assert security.count("payment_confirm_rejected") == 5
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": "0" * 64},
                    headers={**ORIGIN, "x-status-token": "0" * 64})
    assert r.status_code == 404
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good},
                    headers={"x-status-token": out["status_token"]})
    assert r.status_code == 403
    for _ in range(2):  # a valid repeat: the stored status, no Razorpay call, no write
        r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good}, headers=headers)
        assert (r.status_code, r.json()) == (200, status_json(out, "success", "confirmed", moderation="auto_approved"))
    assert world.razorpay.count("fetch_payment") == 0 and world.repo.received == []


def test_confirm_on_a_failed_order_is_still_only_a_report(client, world):
    out = paid_order(client, world)
    url = f"{D}/{out['order_id']}/confirm"
    headers = {**ORIGIN, "x-status-token": out["status_token"]}
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.repo.rows[out["order_id"]]["payment_status"] = "failed"
    good = sign(world.secret("PRIMARY_KEY_SECRET"), f"{out['razorpay_order_id']}|{payment.id}".encode())
    r = client.post(url, json={"razorpay_payment_id": payment.id, "razorpay_signature": good}, headers=headers)
    assert (r.json()["payment_status"], r.json()["state"], r.json()["can_retry"]) == ("failed", "processing", False)
    assert world.razorpay.count("fetch_payment") == 0 and world.repo.received == []


def test_confirm_on_a_paid_order_of_an_unconfigured_account_is_503(client, world):
    """Compatibility note: without the account's key secret the signature cannot be checked, so even an
    already-paid order answers 503 (before S-1 it answered 200 without checking anything)."""
    out = paid_order(client, world)
    world.repo.rows[out["order_id"]].update(payment_status="success", account="secondary")
    r = client.post(f"{D}/{out['order_id']}/confirm", json={"razorpay_payment_id": "pay_TESTabc",
                                                            "razorpay_signature": "0" * 64},
                    headers={**ORIGIN, "x-status-token": out["status_token"]})
    assert (r.status_code, r.json()) == (503, {"error": "Payment verification unavailable"})


# ── webhook (0053: the database signer and receive definer; tests/payments/test_payments_db.py runs the real one) ──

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
    assert world.repo.received == [] and world.razorpay.count("fetch_payment") == 0


def test_webhook_without_a_database_secret_is_503_never_401(client, world, caplog):
    """0052's signer answers NULL with no secret configured: the route answers 503 (Razorpay retries), never 401."""
    world.repo.webhook_secret = None
    raw = webhook_body("payment.captured", "order_TESTns", "pay_TESTns", 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert (r.status_code, r.json()) == (503, {"error": "Webhook verification unavailable"})
    assert world.repo.received == []
    assert [getattr(x, "reason", None) for x in caplog.records if x.getMessage() == "webhook_rejected"] == [
        "webhook_secret_missing"]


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
    assert r.status_code == 400 and world.repo.received == []


@pytest.mark.parametrize("result, status", [({"result": "ignored"}, 200), ({"result": "duplicate"}, 200),
                                            ({"result": "completed", "outcome": "completed"}, 200),
                                            ({"result": "no_secret"}, 503), ({"result": "bad_signature"}, 401),
                                            ({"result": "malformed"}, 400)])
def test_the_definers_result_is_the_answer(client, world, result, status):
    world.repo.results = [result]
    r = post_webhook(client, b'{"event": "order.paid", "payload": {}}', world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert r.status_code == status
    if status == 200:
        assert r.json() == {"status": result["result"]}


def test_webhook_captured_is_cross_checked_server_side_and_hinted(client, world):
    """A capture of a known unpaid V2 order: the API fetches the payment with the order's account and passes the
    definer its moderation hint (auto-approve / !vaani rules; the ban hold is the database's)."""
    out = paid_order(client, world)
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.repo.results = [{"result": "completed", "outcome": "completed"}]
    raw = webhook_body("payment.captured", out["razorpay_order_id"], payment.id, 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert (r.status_code, r.json()) == (200, {"status": "completed"})
    assert world.razorpay.calls[-1] == ("fetch_payment", "primary", payment.id)
    assert world.repo.received == [("authtest-evt-1", {"vaani": False, "auto": True})]


@pytest.mark.parametrize("amount, payment_id, check", [(9999, None, "amount_mismatch"),
                                                       (10000, "pay_TESTnotthere", "payment_not_found")])
def test_a_failed_cross_check_can_only_refuse(client, world, amount, payment_id, check):
    out = paid_order(client, world)
    pid = payment_id or world.razorpay.captured(out["razorpay_order_id"], amount).id
    raw = webhook_body("payment.captured", out["razorpay_order_id"], pid, 10000)
    post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert world.repo.received[-1][1]["app_check"] == check


@pytest.mark.parametrize("reason", ["network", "auth", "bad_response"])
def test_webhook_provider_errors_are_502_for_redelivery(client, world, reason):
    out = paid_order(client, world)
    payment = world.razorpay.captured(out["razorpay_order_id"], 10000)
    world.razorpay.fail["fetch_payment"] = reason
    raw = webhook_body("payment.captured", out["razorpay_order_id"], payment.id, 10000)
    r = post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"))
    assert (r.status_code, r.json()) == (502, {"error": "Payment verification unavailable"})
    assert world.repo.received == []  # nothing recorded: the retry is processed


def test_no_cross_check_for_a_paid_unknown_or_other_event(client, world):
    out = paid_order(client, world)
    world.repo.rows[out["order_id"]]["payment_status"] = "success"
    secret = world.secret("PRIMARY_WEBHOOK_SECRET")
    post_webhook(client, webhook_body("payment.captured", out["razorpay_order_id"], "pay_TESTp", 10000), secret)
    post_webhook(client, webhook_body("payment.captured", "order_NOTOURS1", "pay_TESTq", 10000), secret,
                 event_id="authtest-evt-2")
    post_webhook(client, webhook_body("payment.failed", out["razorpay_order_id"], "pay_TESTr", 10000, status="failed"),
                 secret, event_id="authtest-evt-3")
    assert world.razorpay.count("fetch_payment") == 0 and [m for _, m in world.repo.received] == [{}, {}, {}]


def capture_result(**kw) -> dict:
    return {"result": "unknown_order", "outcome": "unknown_order", "captured_without_donation": True,
            "provider_payment_id": "pay_TESTlate1", "provider_order_id": "order_LEGACYlate1", "account": "primary",
            "event_type": "payment.captured", "amount_paise": 25000, "currency": "INR", **kw}


def test_money_captured_on_an_unknown_order_is_alerted_by_the_definer_never_by_the_api(client, world, caplog):
    """0053 (P5 / coordinator): the receive definer writes the one refund alert per payment id in its own
    transaction; the API never writes it (no runtime path can forge one) and only logs payment_without_donation for
    the call that recorded it. The rows themselves are checked in test_payments_db."""
    secret = world.secret("PRIMARY_WEBHOOK_SECRET")
    world.repo.results = [capture_result(alerted=True), capture_result(alerted=False),
                          {"result": "unknown_order", "outcome": "unknown_order"}]
    for n in range(3):
        raw = webhook_body("payment.captured", "order_LEGACYlate1", "pay_TESTlate1", 25000, created_at=n)
        assert post_webhook(client, raw, secret, event_id=f"authtest-late-{n}").json() == {"status": "unknown_order"}
    assert world.alerts.captures == [] and world.razorpay.count("fetch_payment") == 0
    logged = [getattr(r, "order_id", None) for r in caplog.records
              if r.getMessage() == "payment_without_donation"]
    assert logged == ["order_LEGACYlate1"]  # once: only the call that recorded the alert


def duplicate_events(caplog) -> list[str]:
    return [getattr(r, "order_id", None) for r in caplog.records
            if r.name == "hyperchat.security" and r.getMessage() == "payment_duplicate_capture"]


def test_g3_a_second_captured_payment_on_a_paid_order_is_flagged_never_credited(client, world, caplog):
    """G3: the definer answers already_paid with the stored payment id; another payment id logs
    payment_duplicate_capture once, the same one nothing."""
    secret = world.secret("PRIMARY_WEBHOOK_SECRET")
    paid = {"result": "already_paid", "outcome": "already_paid", "event_type": "payment.captured",
            "paid_with": "pay_TESTfirst", "order_id": "creator-order"}
    world.repo.results = [{**paid, "provider_payment_id": "pay_TESTfirst"},
                          {**paid, "provider_payment_id": "pay_TESTsecond"}]
    raw = webhook_body("payment.captured", "order_TESTg3", "pay_TESTfirst", 10000)
    assert post_webhook(client, raw, secret, event_id="authtest-evt-a").json() == {"status": "already_paid"}
    assert duplicate_events(caplog) == []
    raw = webhook_body("payment.captured", "order_TESTg3", "pay_TESTsecond", 10000)
    assert post_webhook(client, raw, secret, event_id="authtest-evt-b").json() == {"status": "already_paid"}
    assert duplicate_events(caplog) == ["creator-order"]


def test_webhook_event_id_is_passed_only_when_well_formed(client, world):
    raw = b'{"event": "order.paid"}'
    post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id=None)
    post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id="../../etc")
    post_webhook(client, raw, world.secret("PRIMARY_WEBHOOK_SECRET"), event_id="authtest-ok_1")
    assert [e for e, _ in world.repo.received] == [None, None, "authtest-ok_1"]  # the definer hashes the body
    r = client.options(f"{D}/x/status", headers={"origin": FRONT, "access-control-request-method": "GET",
                                                 "access-control-request-headers": "x-status-token"})
    assert r.status_code == 200 and "x-status-token" in r.headers["access-control-allow-headers"]
    assert r.headers["access-control-allow-origin"] == FRONT


def test_routes_unavailable_without_service(client):
    del client.app.state.payments
    assert checkout(client).status_code == 503
    assert client.post(W, content=b"{}").json() == {"error": "Payments are not available"}


# ── upload age (the cleanup deletes unreferenced uploads at 24 h) ───────────────

HOUR_MS = 3_600_000


def aged_key(world, kind: str, age_ms: int) -> str:
    prefix, ext = ("voice-messages", "webm") if kind == "voice" else ("donation-media", "gif")
    key = f"{prefix}/creator-a_{world.clock[0] - age_ms}_{HEX}.{ext}"
    (seed_voice if kind == "voice" else seed_media)(world, key)
    return f"{BASE}/{key}"


@pytest.mark.parametrize("kind, field", [("voice", "voice_message_url"), ("media", "media_url")])
def test_checkout_refuses_an_upload_older_than_23_hours(client, world, kind, field):
    r = checkout(client, amount=200, **{field: aged_key(world, kind, 23 * HOUR_MS + 1)})
    assert (r.status_code, r.json()) == (400, {"error": "This upload has expired. Please upload the file again."})
    assert world.razorpay.calls == [] and world.repo.donations == []
    assert checkout(client, amount=200, **{field: aged_key(world, kind, 23 * HOUR_MS)}).status_code == 201


def test_an_upload_that_expires_during_a_slow_provider_call_is_not_written(client, world):
    url = aged_key(world, "voice", 22 * HOUR_MS)
    real = world.razorpay.create_order

    async def slow(*args, **kwargs):
        order = await real(*args, **kwargs)
        world.clock[0] += 2 * HOUR_MS
        return order

    world.razorpay.create_order = slow
    r = checkout(client, amount=200, voice_message_url=url)
    assert r.status_code == 400 and world.repo.donations == []


# ── a later attempt of the same donation: the checks run again before a payment is started or handed back ──────────

RETRY_KINDS = {"hypersound": {"hypersound_url": f"{BASE}/hypersounds/Air%20Horn.mp3"},
               "voice": {"voice_message_url": f"{BASE}/{VOICE}"}, "media": {"media_url": f"{BASE}/{MEDIA}"},
               "ai_sfx": {"ai_kind": "sfx", "ai_prompt": "rain & thunder" + "&" * 90},  # stored longer than it was typed
               "ai_music": {"ai_kind": "music", "ai_prompt": "slow piano"}}


def retry(client, world, kind: str, change=lambda world: None, **stored):
    """A first attempt with the attachment, `change`, then the later attempt as new_attempt starts it."""
    seed_voice(world)
    seed_media(world, MEDIA)
    r = checkout(client, amount=500, **RETRY_KINDS[kind])
    assert r.status_code == 201, r.text
    first = world.repo.donations[-1]
    src = {**{f: first.get(f) for f in ATTEMPT_FIELDS}, "streamer_slug": "creator-a", "intent_id": "intent-1",
           "status_token_hash": first["status_token_hash"], **stored}
    change(world)
    client.app.state.payments.library._cached = None  # the list of sounds is read again after CACHE_SECONDS
    before = len(world.razorpay.calls), len(world.repo.donations)
    try:
        asyncio.run(client.app.state.payments.next_attempt(src, "razorpay", None))
    except ApiError as exc:
        assert (len(world.razorpay.calls), len(world.repo.donations)) == before, "an order or a row after a refusal"
        return exc.status, exc.reason
    second = world.repo.donations[-1]
    assert len(world.repo.donations) == before[1] + 1 and len(world.razorpay.calls) > before[0]
    assert {f: second[f] for f in ATTEMPT_FIELDS} == {f: src[f] for f in ATTEMPT_FIELDS}  # nothing is exchanged
    return "started"


def _creator(**kw):
    return lambda world: world.public_repo.rows["creator-a"].update(kw)


def _gone(key):
    return lambda world: world.store.objects.pop(key)


@pytest.mark.parametrize("kind", RETRY_KINDS)
def test_a_later_attempt_keeps_an_attachment_that_still_passes(client, world, kind):
    assert retry(client, world, kind) == "started"


@pytest.mark.parametrize("kind, change, refusal", [
    ("hypersound", _gone("hypersounds/Air Horn.mp3"), (400, "hypersound_url_invalid")),
    ("hypersound", _creator(hypersound_enabled=False), (403, "hypersound_disabled")),
    ("hypersound", _creator(soundboard_enabled=True), (400, "hypersound_url_invalid")),  # a board without this sound
    ("voice", _gone(VOICE), (400, "voice_missing")),
    ("voice", lambda w: seed_voice(w, duration_ms="60000"), (400, "voice_too_long")),
    ("voice", lambda w: setattr(w.store, "fail_with", "r2_down"), (502, "storage_failed")),
    ("media", _gone(MEDIA), (400, "media_missing")),
    ("media", _creator(media_upload_enabled=False), (403, "media_disabled")),
    ("media", lambda w: setattr(w.store, "fail_with", "r2_down"), (502, "storage_failed")),
    ("ai_sfx", _creator(ai_sfx_enabled=False), (403, "ai_sfx_disabled")),
    ("ai_sfx", lambda w: w.repo.ai_recent.update({("id-a", "Ravi", "sfx"): (1, True)}), (409, "ai_in_flight")),
    ("ai_sfx", lambda w: w.repo.ai_recent.update({("id-a", "Ravi", "sfx"): (10, False)}), (409, "ai_rate_limited")),
    ("ai_music", _creator(ai_music_enabled=False), (403, "ai_music_disabled")),
    ("ai_music", lambda w: w.repo.ai_recent.update({("id-a", "Ravi", "music"): (5, False)}), (409, "ai_rate_limited")),
], ids=lambda v: v[1] if isinstance(v, tuple) else None)
def test_a_later_attempt_is_refused_before_any_order_when_its_attachment_no_longer_passes(client, world, kind, change,
                                                                                         refusal):
    assert retry(client, world, kind, change) == refusal


@pytest.mark.parametrize("kind, stored, reason", [
    ("voice", {"voice_message_url": f"{BASE}/{VOICE.replace('creator-a', 'no-media')}"}, "voice_url_invalid"),
    ("media", {"media_url": f"{BASE}/{MEDIA.replace('creator-a', 'no-media')}"}, "media_url_invalid"),
    ("media", {"media_url": f"{BASE}/{VOICE}"}, "media_url_invalid")], ids=["voice_owner", "media_owner", "wrong_kind"])
def test_a_later_attempt_refuses_another_creators_file_and_the_wrong_kind(client, world, kind, stored, reason):
    assert retry(client, world, kind, **stored) == (400, reason)


def test_a_later_attempt_finds_a_sound_whose_board_slot_has_an_older_address(client, world):
    """The first attempt stores the address under the current base; the slot may still carry the one from before."""
    old = "https://old-media.example.test/hypersounds/Air%20Horn.mp3"
    stored = "hypersounds/Air Horn.mp3"
    world.public_repo.rows["creator-a"]["soundboard_enabled"] = True
    world.public_repo.slots = ([{"id": "p1", "display_name": "Horn", "audio_url": old, "image_url": None,
                                 "audio_key": stored, "default_order_index": 0}],
                               [{"id": "s1", "platform_slot_id": "p1", "is_visible": True, "order_index": 0,
                                 "display_name": None, "audio_url": None, "audio_key": None, "image_url": None}])
    assert retry(client, world, "hypersound") == "started"


@pytest.mark.parametrize("kind", ["voice", "media"])
def test_a_later_attempt_takes_the_stored_file_of_its_donation_however_old_it_is(client, world, kind):
    """The clean-up never deletes a file that a donation row names; a first donation's file still has its age limit."""
    assert retry(client, world, kind, lambda w: w.clock.__setitem__(0, w.clock[0] + 30 * HOUR_MS)) == "started"


class FakePages:
    """The Stripe client and its read-only reader: hosted pages that are open until they are closed."""

    def __init__(self) -> None:
        self.state: dict[str, SessionState] = {}
        self.closed: list[str] = []

    async def create_session(self, *, amount, currency, **_kw):
        sid = f"cs_test_{len(self.state)}"
        self.state[sid] = SessionState(sid, "open", "unpaid", None)
        return Session(sid, f"https://checkout.stripe.com/c/pay/{sid}", amount, currency)

    async def session_state(self, sid):
        return self.state[sid]

    async def expire_session(self, sid):
        self.closed.append(sid)
        self.state[sid] = SessionState(sid, "expired", "unpaid", None)


class FakeAttempts:
    """AttemptStore over the fake repository: every donation belongs to one intent."""

    def __init__(self, world) -> None:
        self.world, self.final, self.while_closing = world, set(), lambda world: None

    async def source(self, order_id):
        row = next(d for d in self.world.repo.donations if d["order_id"] == order_id)
        return {**{f: row.get(f) for f in ATTEMPT_FIELDS}, "streamer_slug": "creator-a", "intent_id": "intent-1",
                "status_token_hash": row["status_token_hash"]}

    async def attempts(self, _intent_id):
        return [{"order_id": d["order_id"], "payment_provider": d.get("payment_provider", "razorpay"),
                 "payment_status": "pending", "provider_order_id": d["provider_order_id"],
                 "account": d["payment_account"], "amount": d["amount"], "amount_inr": d["amount_inr"],
                 "currency": d["currency"], "final": d["order_id"] in self.final}
                for d in reversed(self.world.repo.donations)]

    async def mark_final(self, order_id, _attested):
        self.while_closing(self.world)
        self.final.add(order_id)
        return "final"


class Later:
    """A first attempt that is still open (at Stripe or Razorpay), then the donor's later attempts, by the route."""

    def __init__(self, client, world, first: str, **kw) -> None:
        self.client, self.world, self.pages = client, world, FakePages()
        payments = client.app.state.payments
        payments.stripe = payments.stripe_reader = self.pages
        payments.countries, payments.stripe_minimums = StaticCountry("US"), {"INR": Decimal("1"), "USD": Decimal("1")}
        payments.attempts = self.attempts = FakeAttempts(world)
        r = checkout(client, gateway=first, **{"amount": 500, **kw})
        assert r.status_code == 201, r.text
        self.first = r.json()

    def ask(self, gateway: str = "razorpay"):
        self.client.app.state.payments.library._cached = None
        return self.client.post(f"{D}/{self.first['order_id']}/attempts", json={"gateway": gateway},
                                headers={**ORIGIN, "x-status-token": self.first["status_token"]})

    def made(self) -> tuple[int, int, int]:
        return len(self.world.razorpay.calls), len(self.pages.state), len(self.world.repo.donations)


SOUND = "hypersounds/Air Horn.mp3"


def _rate(value: str, **kw):
    return lambda world: setattr(world.public_repo, "rates", Rates(
        {**BUILT_IN.to_inr, "USD": Decimal(value)}, **{"id": 1, "rate_date": date.today(), **kw}))


@pytest.mark.parametrize("change, status, error", [
    (_gone(SOUND), 400, NOT_CONTINUED),
    (_creator(hypersound_enabled=False), 403, NOT_CONTINUED),
    (_creator(min_hypersound_amount_inr=Decimal("5000")), 400, "HyperSounds require minimum"),
    (_rate("100", rate_date=date(2020, 1, 1)), 503, "This currency isn't available right now"),
    (lambda w: w.public_repo.blocks.update({"id-a": "kyc_required"}), 503, "Donations are temporarily unavailable"),
], ids=["sound_withdrawn", "switched_off", "minimum_raised", "rate_too_old", "creator_blocked"])
def test_a_refused_later_attempt_leaves_the_open_stripe_page_open(client, world, change, status, error):
    _rate("100")(world)
    later = Later(client, world, "stripe", amount=20, currency="USD", **RETRY_KINDS["hypersound"])
    made = later.made()
    change(world)
    r = later.ask()
    assert r.status_code == status and r.json()["error"].startswith(error), r.text
    assert later.pages.closed == [] and later.attempts.final == set() and later.made() == made


def test_a_stripe_method_that_is_not_offered_any_more_leaves_the_open_page_open(client, world):
    later = Later(client, world, "stripe")
    client.app.state.payments.stripe_minimums = {}
    assert later.ask("stripe").status_code == 400 and later.pages.closed == []


def _launch(client, *closed: str) -> None:
    async def gate(gateway):
        return gateway not in closed, []
    client.app.state.payments.launch_gate = gate


@pytest.mark.parametrize("change, gateway, status, error", [
    (lambda c, w: w.repo.settings["id-a"].update(razorpay_account=None), "razorpay", 503, ON_HOLD),
    (lambda c, w: setattr(w.razorpay, "probe_result", "invalid_key"), "razorpay", 503, ON_HOLD),
    (lambda c, w: setattr(w.razorpay, "probe_result", "network_error"), "razorpay", 502, UNAVAILABLE),
    (lambda c, w: w.repo.settings["id-a"].update(order_prefix=None), "stripe", 503, ON_HOLD),
    (lambda c, w: _launch(c, "razorpay"), "razorpay", 503, ON_HOLD),
    (lambda c, w: _launch(c, "stripe"), "stripe", 503, ON_HOLD),
], ids=["account_missing", "account_on_hold", "account_unknown", "no_order_prefix", "switch_closed_razorpay",
        "switch_closed_stripe"])
def test_an_account_or_launch_switch_that_refuses_leaves_the_open_stripe_page_open(client, world, change, gateway,
                                                                                  status, error):
    later = Later(client, world, "stripe")
    change(client, world)
    r = later.ask(gateway)
    assert (r.status_code, r.json()) == (status, {"error": error})
    assert later.pages.closed == [] and later.attempts.final == set()
    assert later.pages.state[world.repo.donations[0]["provider_order_id"]].status == "open"
    assert len(later.pages.state) == len(world.repo.donations) == 1 and world.razorpay.count("create_order") == 0


@pytest.mark.parametrize("gateway", ["razorpay", "stripe"])
def test_a_launch_switch_closed_while_the_stripe_page_is_closed_gets_no_new_order(client, world, gateway):
    later = Later(client, world, "stripe")
    later.attempts.while_closing = lambda world: _launch(client, gateway)
    r = later.ask(gateway)
    assert (r.status_code, r.json()) == (503, {"error": ON_HOLD}) and len(later.pages.closed) == 1
    assert len(later.pages.state) == len(world.repo.donations) == 1 and world.razorpay.count("create_order") == 0


def test_sounds_switched_off_while_the_stripe_page_is_closed_get_no_new_order(client, world):
    later = Later(client, world, "stripe", **RETRY_KINDS["hypersound"])
    later.attempts.while_closing = _creator(hypersound_enabled=False)
    r = later.ask()
    assert (r.status_code, r.json()) == (403, {"error": NOT_CONTINUED})
    assert len(later.pages.closed) == 1 and world.razorpay.count("create_order") == 0
    assert len(later.pages.state) == len(world.repo.donations) == 1


@pytest.mark.parametrize("gateway", ["razorpay", "stripe"])
def test_a_later_attempt_after_an_open_stripe_page_keeps_the_sound(client, world, gateway):
    later = Later(client, world, "stripe", **RETRY_KINDS["hypersound"])
    r = later.ask(gateway)
    assert r.status_code == 201 and len(later.pages.closed) == 1, r.text
    first, second = world.repo.donations
    assert second.get("payment_provider", "razorpay") == gateway
    assert second["hypersound_url"] == first["hypersound_url"] and second["order_id"] != first["order_id"]


@pytest.mark.parametrize("change, undo, status, error", [
    (_gone(SOUND), lambda w: w.store.seed_library(SOUND), 400, NOT_CONTINUED),
    (lambda w: w.public_repo.blocks.update({"id-a": "kyc_required"}), lambda w: w.public_repo.blocks.clear(), 503,
     "Donations are temporarily unavailable")], ids=["sound_withdrawn", "creator_blocked"])
def test_an_open_razorpay_order_is_handed_back_only_while_the_checks_pass(client, world, change, undo, status, error):
    later = Later(client, world, "razorpay", **RETRY_KINDS["hypersound"])
    made = later.made()
    change(world)
    r = later.ask()
    assert (r.status_code, r.json()) == (status, {"error": error})
    undo(world)
    r = later.ask()
    assert r.status_code == 200 and r.json()["reused"] is True and later.made() == made
    assert {k: r.json()[k] for k in ("order_id", "razorpay_order_id")} == {
        k: later.first[k] for k in ("order_id", "razorpay_order_id")}


@pytest.mark.parametrize("first", ["razorpay", "stripe"])
@pytest.mark.parametrize("kind, change, status, error", [
    ("voice", lambda w: setattr(w.store, "fail_with", "r2_down"), 502,
     "Could not check the attachment. Please try again."),
    ("ai_music", lambda w: w.repo.ai_recent.update({("id-a", "Ravi", "music"): (5, False)}), 409,
     "Too many AI sounds from you for this creator in the last hour"),
    ("ai_sfx", lambda w: w.repo.ai_recent.update({("id-a", "Ravi", "sfx"): (1, True)}), 409,
     "Your previous AI sound is still being made")], ids=["storage", "hourly_limit", "in_flight"])
def test_a_refusal_that_may_pass_later_keeps_the_checkouts_own_text(client, world, first, kind, change, status, error):
    seed_voice(world)
    later = Later(client, world, first, **RETRY_KINDS[kind])
    made = later.made()
    change(world)
    r = later.ask()
    assert (r.status_code, r.json()) == (status, {"error": error})
    assert later.pages.closed == [] and later.made() == made


@pytest.mark.parametrize("first", ["razorpay", "stripe"])
@pytest.mark.parametrize("kw", [{"name": "Zorblat"}, {"message": "a zorblat for you"},
                                {"ai_kind": "sfx", "ai_prompt": "zorblat in the rain"}],
                         ids=["name", "message", "prompt"])
def test_a_later_attempt_runs_the_word_filter_again(client, world, monkeypatch, first, kw):
    from app.payments import service as payment_service

    later = Later(client, world, first, **kw)
    made = later.made()

    def tightened(donor, content, *a, **k):
        if "zorblat" in f"{donor} {content}".lower():
            return SimpleNamespace(allowed=False, invalid=False, category="term")
        return moderation.moderate_for_tts(donor, content, *a, **k)
    monkeypatch.setattr(payment_service, "moderate_for_tts", tightened)
    r = later.ask()
    assert (r.status_code, r.json()) == (422, {"error": NOT_CONTINUED})
    assert later.pages.closed == [] and later.made() == made


def _seconds(value: int):
    return lambda world: seed_voice(world, duration_ms=str(value * 1000))


@pytest.mark.parametrize("first, rates, seconds, status", [
    ("razorpay", ("80", "50"), (15, 15), 200),  # the open order keeps its stored 320 INR: 20 seconds
    ("razorpay", ("50", "80"), (9, 15), 400),   # its stored 200 INR allow 10 seconds, whatever today's rate is
    ("stripe", ("80", "50"), (15, 15), 400),    # a new order has today's 200 INR
    ("stripe", ("50", "80"), (9, 15), 201),     # a new order has today's 320 INR
], ids=["open_order_rate_fell", "open_order_rate_rose", "new_order_rate_fell", "new_order_rate_rose"])
def test_the_voice_limit_uses_the_amount_in_inr_of_the_order_it_is_for(client, world, first, rates, seconds, status):
    _rate(rates[0])(world)
    _creator(min_voice_amount_inr=Decimal("50"))(world)
    _seconds(seconds[0])(world)
    later = Later(client, world, first, amount=4, currency="USD", **RETRY_KINDS["voice"])
    _rate(rates[1])(world)
    _seconds(seconds[1])(world)
    r = later.ask()
    assert r.status_code == status, r.text
    if status == 400:
        assert r.json() == {"error": NOT_CONTINUED} and later.pages.closed == []
    if status == 201:
        assert world.repo.donations[-1]["amount_inr"] == Decimal("320.00")


def _named_by_id(world, kind: str) -> tuple[dict, str]:
    """The checkout's identifier for a sound or an uploaded file, and that object's key."""
    if kind == "hypersound":
        return {"sound_id": IDS.sound_id("hypersounds/Air Horn.mp3")}, "hypersounds/Air Horn.mp3"
    upload_id, key = seed_upload(world, kind)
    return {UPLOADS[kind][2]: upload_id}, key


@pytest.mark.parametrize("kind", ["hypersound", "voice", "media"])
@pytest.mark.parametrize("first", ["stripe", "razorpay"])
def test_a_donation_made_by_identifier_gets_a_later_attempt_with_the_same_file(client, world, kind, first):
    """The first attempt stores the file's address, never the identifier; the later one is checked and made from that."""
    named, key = _named_by_id(world, kind)
    later = Later(client, world, first, **named)
    (row,) = world.repo.donations
    column = "hypersound_url" if kind == "hypersound" else UPLOADS[kind][3]
    assert row[column] == world.store.public_url(key) and not set(named) & set(row)
    world.clock[0] += 30 * HOUR_MS  # an upload is too old for a new donation by now
    saved = world.store.objects.pop(key)
    r = later.ask()
    assert (r.status_code, r.json()["error"]) == (400, NOT_CONTINUED), r.text
    assert world.repo.donations == [row] and later.pages.closed == []
    world.store.objects[key] = saved
    r = later.ask()
    assert r.status_code in (200, 201), r.text
    if first == "razorpay":  # the open order itself is handed back
        assert r.json()["order_id"] == later.first["order_id"] and world.repo.donations == [row]
        return
    _, second = world.repo.donations
    assert {f: second.get(f) for f in ATTEMPT_FIELDS} == {f: row.get(f) for f in ATTEMPT_FIELDS}
    assert second["order_id"] == r.json()["order_id"] != row["order_id"] and len(later.pages.closed) == 1
