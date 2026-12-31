"""Phase 11 units (no database, no real Telegram/Discord): escaping, message building, permissions, API error
classification (mocked transports), Discord signatures, the notification job's decisions, and both webhooks'
authentication, deduplication, callback authorization and logging."""

import asyncio
import html
import json
import logging
import re
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import SecretStr

from app.bots import format as fmt
from app.bots.clients import DiscordClient, TelegramClient, verify_discord
from app.bots.discord import DiscordBot
from app.bots.notify import ModeratorNotifyHandler
from app.bots.permissions import can
from app.bots.repository import MAX_ASSIGNMENTS, Target, new_callback_id
from app.bots.telegram import TelegramBot
from app.dashboard.moderation import NotPaid, Step, TextShown
from app.dashboard.repository import BotActor, DashboardRepository
from app.jobs.queue import Job
from app.jobs.retry import Permanent, Retryable
from app.security.nonce_store import NonceReplayError
from app.storage.memory import InMemoryObjectStore
from app.storage.r2 import R2Config, R2Store

BASE, FRONT = "https://media.example.test", "https://app.example.test"
SID, DID = str(uuid.uuid4()), str(uuid.uuid4())
TOKEN, SECRET = "123456:TEST-ONLY-bot-token-abcdef", "TEST-ONLY-webhook-secret-0123456789"
HOSTILE_NAME = "<b>x</b> & @everyone **bold** `code` <@1234567890123456>"
MESSAGE = "a private donor message </i><script>alert(1)</script> @here"


def run(coro):
    return asyncio.run(coro)


def donation(**kw):
    d = dict(id=DID, streamer_id=SID, streamer_slug="ankit", streamer_name="Ankit", donor_name=HOSTILE_NAME,
             amount=Decimal("150.00"), currency="INR", message=MESSAGE, message_visible=True, payment_status="success",
             moderation_status="pending", voice_message_url=None, media_url=None, media_type=None,
             hypersound_url=None, ai_kind=None, ai_prompt=None,
             created_at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC), mod_notified=False, too_old=False,
             telegram_enabled=True, discord_enabled=True, discord_moderation_channel_id=None,
             text_approval_required=True, voice_approval_required=True, media_approval_required=True)
    d.update(kw)
    return d


def moderator(**kw):
    m = dict(id=str(uuid.uuid4()), streamer_id=SID, mod_name="Mod <i>", telegram_user_id="111111111",
             discord_user_id="222222222222222222", role="moderator", can_approve=True, can_reject=True,
             can_hide_message=True, can_ban=False, is_active=True, total_actions=7, telegram_enabled=True,
             discord_enabled=True, text_approval_required=True, voice_approval_required=True, media_approval_required=True,
             streamer_name="Ankit", streamer_slug="ankit",
             created_at=datetime(2026, 1, 1, tzinfo=UTC), discord_moderation_channel_id=None)
    m.update(kw)
    return m


# ── escaping and messages (D8) ──────────────────────────────────────────────

def test_telegram_text_escapes_all_donor_text():
    text = fmt.telegram_text(donation())
    assert "<b>x</b>" not in text and "&lt;b&gt;x&lt;/b&gt; &amp; @everyone" in text
    assert "<script>" not in text and "&lt;script&gt;" in text and "₹150 INR" in text
    hidden = fmt.telegram_text(donation(message_visible=False))
    assert "script" not in hidden


def test_message_excerpt():
    long = donation(message="x" * 300, moderation_status="auto_approved")  # nothing left to decide
    assert "x" * 200 + "..." in fmt.telegram_text(long) and "x" * 201 not in fmt.telegram_text(long)


def test_discord_payload_escapes_and_limits_mentions():
    mods = ["333333333333333333", "444444444444444444"]
    p = fmt.discord_payload(donation(), {"approve": "m:" + "a" * 16}, [("📊 Dashboard", f"{FRONT}/?streamer=ankit")], mods)
    assert p["allowed_mentions"] == {"parse": [], "users": mods}  # donor text can never ping anyone
    assert p["content"].startswith("<@333333333333333333> <@444444444444444444>")
    raw = json.dumps(p)
    assert "**bold**" not in raw and "\\\\*\\\\*bold\\\\*\\\\*" in raw and "\\\\<\\\\@1234567890123456\\\\>" in raw
    assert p["components"][0]["components"][0]["custom_id"] == "m:" + "a" * 16
    approved = fmt.discord_payload(donation(moderation_status="auto_approved"), {}, [], mods)
    assert "content" not in approved and approved["allowed_mentions"]["users"] == []


VOICE_URL = f"{BASE}/voice-messages/ankit_1800000000000_{'a' * 32}.webm"
DASHBOARD = [("📊 Dashboard", f"{FRONT}/?streamer=ankit")]


def media_store(**attrs):
    store = InMemoryObjectStore(BASE)
    for name, value in attrs.items():
        setattr(store, name, value)
    return store


NO_MEDIA = {"no_store": None, "cannot_sign": media_store(can_sign=False),
            "signer_fails": media_store(fail_with="r2_boom", fail_ops={"sign"}),
            "too_long": media_store(presign_get=lambda url, expires_in: "https://r2.example.test/" + "x" * 489)}


def test_links_sign_only_this_creators_uploads():
    store = media_store()
    signed = store.presign_get(VOICE_URL, expires_in=3600)
    assert signed != VOICE_URL
    assert fmt.links(donation(voice_message_url=VOICE_URL), BASE, FRONT, store) == [("🎵 Listen Voice", signed),
                                                                                   *DASHBOARD]
    bad = VOICE_URL.replace("ankit_", "other_")
    assert fmt.links(donation(voice_message_url=bad), BASE, FRONT, store) == DASHBOARD
    assert fmt.links(donation(media_url="https://evil.example/x.png"), BASE, FRONT, store) == DASHBOARD


@pytest.mark.parametrize("case", NO_MEDIA)
def test_no_media_button_and_never_the_stored_url(case):
    assert fmt.links(donation(voice_message_url=VOICE_URL), BASE, FRONT, NO_MEDIA[case]) == DASHBOARD


def test_a_512_character_signed_url_is_kept():
    url = "https://r2.example.test/" + "x" * 488
    store = media_store(presign_get=lambda _, expires_in: url)
    assert len(url) == 512
    assert fmt.links(donation(voice_message_url=VOICE_URL), BASE, FRONT, store)[0] == ("🎵 Listen Voice", url)


def test_longest_real_r2_signed_url_fits_a_discord_button():
    store = R2Store(R2Config(f"https://{'0' * 32}.r2.cloudflarestorage.com", "hyperchat-prod-media", BASE,
                             SecretStr("w" * 32), SecretStr("w" * 64), SecretStr("r" * 32), SecretStr("r" * 64)))
    slug = "s" * 64
    for column, url in (("voice_message_url", f"{BASE}/voice-messages/{slug}_1800000000000_{'a' * 32}.webm"),
                        ("media_url", f"{BASE}/donation-media/{slug}_1800000000000_{'a' * 32}.webp")):
        buttons = fmt.links(donation(streamer_slug=slug, **{column: url}), BASE, FRONT, store)
        assert len(buttons) == 2 and "X-Amz-Expires=3600" in buttons[0][1] and len(buttons[0][1]) <= 512


MEDIA_URL = f"{BASE}/donation-media/ankit_1800000000000_{'a' * 32}.png"
LIBRARY_URL, OWN_SOUND_URL = f"{BASE}/hypersounds/air%20horn.mp3", f"{BASE}/soundboards/ankit/{uuid.uuid4()}.mp3"
FILES = {"voice_message_url": VOICE_URL, "media_url": MEDIA_URL, "hypersound_url": LIBRARY_URL}
CANNOT_OPEN = "Could not be opened"


STORED = []  # the actions the last message's buttons were stored with


def telegram_message(d, store):
    """What the job sends one Telegram moderator: (text, the action buttons, the links)."""
    repo = FakeRepo(d, [moderator(can_ban=True)])
    tg, sent = sends([])
    assert finish(run(handler(repo, tg=tg, store=store).run(job())), repo)["sent"] == 1
    buttons = [b for r in sent[0]["reply_markup"]["inline_keyboard"] for b in r]
    assert len(repo.callbacks) == len([b for b in buttons if "callback_data" in b])  # no unused Approve row either
    STORED[:] = [kw["action"] for _, kw in repo.callbacks]
    return sent[0]["text"], {b["text"] for b in buttons if "callback_data" in b}, [b["url"] for b in buttons if "url" in b]


def pending_message(d, store):
    """The same, from the /pending command."""
    class Repo(BotRepo):
        async def pending_donations(self, sid, limit=5):
            return [d]
    sent, repo = [], Repo(assignments=[moderator(can_ban=True)])
    run(tbot(repo, sent=sent, store=store).handle(command("/pending")))
    body = next(b for b in sent if b.get("reply_markup"))
    buttons = [b for r in body["reply_markup"]["inline_keyboard"] for b in r]
    assert len(repo.callbacks) == len([b for b in buttons if "callback_data" in b])
    STORED[:] = [kw["action"] for kw in repo.callbacks]
    return body["text"], {b["text"] for b in buttons if "callback_data" in b}, [b["url"] for b in buttons if "url" in b]


def discord_message(d, store, channel):
    """The same, as a Discord direct message or a post in the moderation channel."""
    sent = []

    def answer(request):
        if request.url.path.endswith("/messages"):
            sent.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "888888888888888888"})
    repo = FakeRepo({**d, "telegram_enabled": False, "discord_moderation_channel_id": channel}, [moderator(can_ban=True)])
    dc = DiscordClient(TOKEN, httpx.MockTransport(answer))
    assert finish(run(handler(repo, dc=dc, store=store).run(job())), repo)["sent"] == 1
    buttons = [b for r in sent[0]["components"] for b in r["components"]]
    STORED[:] = [kw["action"] for _, kw in repo.callbacks]
    text = "\n".join(f"{f['name']}: {f['value']}" for f in sent[0]["embeds"][0]["fields"])
    return text, {b["label"] for b in buttons if "custom_id" in b}, [b["url"] for b in buttons if "url" in b]


ROUTES = {"telegram": telegram_message, "pending_command": pending_message,
          "discord_dm": lambda d, s: discord_message(d, s, None),
          "discord_channel": lambda d, s: discord_message(d, s, "777777777777777777")}
OTHERS = {"❌ Reject", "🚫 Ban"}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("column", FILES)
def test_a_file_with_a_link_can_be_opened_and_approved(route, column):
    store = media_store()
    text, actions, urls = ROUTES[route](donation(message=None, media_type="image", **{column: FILES[column]}), store)
    assert actions == {"✅ Approve", *OTHERS} and CANNOT_OPEN not in text
    assert urls == [store.presign_get(FILES[column], expires_in=3600), DASHBOARD[0][1]]


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("column", FILES)
@pytest.mark.parametrize("case", [*NO_MEDIA, "not_this_creators"])
def test_a_file_without_a_link_is_said_so_and_has_no_approve_button(route, column, case):
    url = "https://evil.example/x.mp3" if case == "not_this_creators" else FILES[column]
    store = media_store() if case == "not_this_creators" else NO_MEDIA[case]
    text, actions, urls = ROUTES[route](donation(message=None, media_type="image", **{column: url}), store)
    assert actions == OTHERS and urls == [DASHBOARD[0][1]]  # refusing content always works
    assert CANNOT_OPEN in text and "Approve" in text and "Linked" not in text and "attached" not in text
    assert url not in text


@pytest.mark.parametrize("route", ROUTES)
def test_one_missing_file_of_two_is_enough_to_withhold_approve(route):
    d = donation(message=None, voice_message_url=VOICE_URL, media_url="https://evil.example/x.png")
    text, actions, _ = ROUTES[route](d, media_store())
    assert actions == OTHERS and "Linked" in text and CANNOT_OPEN in text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("kind, name", [("sfx", "AI sound effect"), ("music", "AI music")])
def test_a_held_ai_sound_is_named_with_its_whole_prompt_escaped(route, kind, name):
    prompt = "<b>*" + "x" * 492 + "</b>"  # 500 characters, the most checkout accepts
    text, actions, _ = ROUTES[route](donation(message=None, ai_kind=kind, ai_prompt=prompt), None)
    assert name in text and "x" * 492 in text and prompt not in text and "..." not in text
    assert actions == {"✅ Approve", *OTHERS}  # no file exists yet: the prompt is what there is to review


TOO_LONG = "too long to be shown whole"


def as_read(route, text):
    """The text as the moderator's app shows it, its escapes taken away."""
    return re.sub(r"\\(.)", r"\1", text) if route.startswith("discord") else html.unescape(text)


# 500 characters, the most checkout stores: plain, all escaped, two UTF-16 units each, stored entities
@pytest.mark.parametrize("message", ["x" * 499 + "y", "<*_`>" * 100, "\U0001f600" * 500, "&lt;" * 125],
                         ids=["plain", "escaped", "emoji", "entities"])
@pytest.mark.parametrize("route", ROUTES)
def test_a_pending_message_is_shown_whole_with_approve(route, message):
    text, actions, _ = ROUTES[route](donation(message=message), media_store())
    assert message in as_read(route, text) and TOO_LONG not in text
    assert actions == {"✅ Approve", "🙈 Hide Msg", *OTHERS}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("long", [{"message": "<" * 501},
                                  {"message": None, "ai_kind": "sfx", "ai_prompt": "<" * 501}], ids=["message", "prompt"])
def test_a_pending_text_that_cannot_be_shown_whole_has_no_approve_button(route, long):
    text, actions, _ = ROUTES[route](donation(donor_name="Asha", **long), media_store())
    assert "<" * 500 + "..." in as_read(route, text) and "<" * 501 not in as_read(route, text)
    assert TOO_LONG in text and "Approve" in text
    assert actions == ({"🙈 Hide Msg", *OTHERS} if long["message"] else OTHERS)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("message, visible, hidden", [
    (MESSAGE, False, True), (MESSAGE, True, False), (None, False, False), ("x" * 501, False, True),
], ids=["hidden", "shown", "none", "long"])
def test_a_message_says_hidden_exactly_when_its_approve_button_is_the_hidden_one(route, message, visible, hidden):
    text, actions, _ = ROUTES[route](donation(message=message, message_visible=visible), media_store())
    assert (fmt.HIDDEN in text) is hidden and "✅ Approve" in actions
    assert ("approve_hidden" in STORED, "approve" in STORED) == (hidden, not hidden)
    assert visible or ("script" not in text and "xxx" not in text)  # the hidden text itself is never sent


@pytest.mark.parametrize("filler", ["<", "\U0001f600"], ids=["escaped", "emoji"])
@pytest.mark.parametrize("size", [500, 501])
def test_the_longest_message_stays_within_both_services_limits(filler, size):
    d = donation(donor_name="<" * 100, message=filler * size, ai_kind="music", ai_prompt=filler * size,
                 voice_message_url="https://evil.example/x.webm", media_url=MEDIA_URL, hypersound_url=LIBRARY_URL)

    def units(text):  # UTF-16, the larger way to count
        return len(text.encode("utf-16-le")) // 2
    buttons = fmt.links(d, BASE, FRONT, media_store())
    assert units(html.unescape(re.sub(r"</?[bi]>", "", fmt.telegram_text(d, buttons)))) <= 4096
    embed = fmt.discord_payload(d, {}, buttons, [])["embeds"][0]
    assert all(0 < units(f["value"]) <= 1024 and units(f["name"]) <= 256 for f in embed["fields"])
    assert units(embed["title"] + embed["footer"]["text"] + "".join(f["name"] + f["value"] for f in embed["fields"])) <= 6000


@pytest.mark.parametrize("url", [LIBRARY_URL, f"{BASE}/hypersounds/air horn.mp3", OWN_SOUND_URL])
def test_a_held_hypersound_is_named_and_linked(url):
    text, _, urls = telegram_message(donation(message=None, hypersound_url=url), media_store())
    assert "HyperSound" in text and len(urls) == 2


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("url", [
    OWN_SOUND_URL.replace("/ankit/", "/other/"),               # another creator's sound
    VOICE_URL, MEDIA_URL,                                      # this creator's files, but not a HyperSound
    LIBRARY_URL.replace(BASE, "https://evil.example"),         # another host
    LIBRARY_URL + "?x=1", f"{BASE}/hypersounds/../x.mp3", f"{BASE}/private/x.mp3"],
    ids=["other_creator", "voice", "picture", "other_host", "query", "relative", "other_folder"])
def test_a_hypersound_the_player_would_refuse_gets_no_link_and_no_approve(route, url):
    text, actions, urls = ROUTES[route](donation(message=None, hypersound_url=url), media_store())
    assert urls == [DASHBOARD[0][1]] and actions == OTHERS and CANNOT_OPEN in text


def test_an_auto_approved_sound_message_is_unchanged():
    plain = donation(moderation_status="auto_approved", message=None)
    for sound in ({"hypersound_url": LIBRARY_URL}, {"ai_kind": "sfx", "ai_prompt": "a loud horn"}):
        for store in (media_store(), None):
            assert telegram_message({**plain, **sound}, store) == telegram_message(plain, store)


def test_keyboard_layout():
    kb = fmt.telegram_keyboard({"approve": "m:a", "ban_donor": "m:b"}, [("📊 Dashboard", "https://x/y")])
    assert kb == [[{"text": "✅ Approve", "callback_data": "m:a"}], [{"text": "🚫 Ban", "callback_data": "m:b"}],
                  [{"text": "📊 Dashboard", "url": "https://x/y"}]]


@pytest.mark.parametrize("mod, allowed", [
    ({"role": "owner", "can_approve": False, "can_ban": False}, {"approve", "reject", "hide_message", "ban_donor"}),
    ({"role": "viewer"}, set()),
    ({}, {"approve", "reject", "hide_message"}),
    ({"can_ban": True, "can_reject": False}, {"approve", "hide_message", "ban_donor"}),
    ({"can_approve": None, "can_ban": None}, {"approve", "reject", "hide_message"}),  # column defaults
    ({"is_active": False, "role": "owner"}, set()),
])
def test_permissions(mod, allowed):
    m = moderator(**mod)
    assert {a for a in ("approve", "reject", "hide_message", "ban_donor", "replay") if can(m, a)} == allowed


def test_callback_ids():
    ids = {new_callback_id() for _ in range(200)}
    assert len(ids) == 200 and all(len(i) == 16 and i.isalnum() for i in ids)


# ── clients (mocked transports) ─────────────────────────────────────────────

def telegram(handler):
    return TelegramClient(TOKEN, httpx.MockTransport(handler))


@pytest.mark.parametrize("status, body, kind, reason, retry_after", [
    (429, {"ok": False, "parameters": {"retry_after": 7}}, Retryable, "telegram_rate_limited", 7.0),
    (502, {}, Retryable, "telegram_server_error", None),
    (400, {"ok": False, "description": "Bad Request: can't parse " + MESSAGE}, Permanent, "telegram_rejected", None),
    (401, {}, Permanent, "telegram_unauthorized", None), (403, {}, Permanent, "telegram_forbidden", None),
    (404, {}, Permanent, "telegram_not_found", None),
])
def test_telegram_errors(status, body, kind, reason, retry_after):
    with pytest.raises(kind) as exc:
        run(telegram(lambda r: httpx.Response(status, json=body)).send_message("1", "hi"))
    assert exc.value.reason == reason and TOKEN not in str(exc.value) and MESSAGE not in str(exc.value)
    if kind is Retryable:
        assert exc.value.retry_after == retry_after


def test_telegram_send_and_network_errors():
    seen = {}

    def ok(request):
        seen["url"], seen["body"] = str(request.url), json.loads(request.content)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})
    assert run(telegram(ok).send_message("123", "<b>x</b>", [[{"text": "a", "callback_data": "m:x"}]])) == "42"
    assert seen["url"].endswith("/sendMessage") and seen["body"]["parse_mode"] == "HTML" and seen["body"]["chat_id"] == 123
    for error, reason in ((httpx.ReadTimeout("t"), "telegram_timeout"), (httpx.ConnectError("c"), "telegram_network")):
        def boom(request, e=error):
            raise e
        with pytest.raises(Retryable) as exc:
            run(telegram(boom).send_message("1", "x"))
        assert exc.value.reason == reason and TOKEN not in str(exc.value)
    assert TOKEN not in repr(telegram(ok))


def test_discord_client():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, request.headers["authorization"]))
        if request.url.path.endswith("/users/@me/channels"):
            return httpx.Response(200, json={"id": "999999999999999999"})
        if request.url.path.endswith("/messages"):
            return httpx.Response(200, json={"id": "888"})
        return httpx.Response(429, json={"retry_after": 1.5})
    c = DiscordClient(TOKEN, httpx.MockTransport(handler))
    assert run(c.open_dm("222222222222222222")) == "999999999999999999"
    assert run(c.create_message("999999999999999999", {"content": "x"})) == "888"
    with pytest.raises(Retryable) as exc:
        run(c.get_application())
    assert exc.value.retry_after == 1.5 and calls[0][2] == f"Bot {TOKEN}"


class BrokenBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b'{"id": '
        raise httpx.ReadError("the connection broke")


@pytest.mark.parametrize("answer", [
    lambda: httpx.Response(200, html="<html>"), lambda: httpx.Response(200, json=[]), lambda: httpx.Response(200, json=None),
    lambda: httpx.Response(200, json={}), lambda: httpx.Response(200, json={"id": None}), lambda: httpx.Response(204),
    lambda: httpx.Response(200, stream=BrokenBody()),
])
def test_a_discord_message_answered_with_2xx_is_sent_whatever_the_body(answer):
    c = DiscordClient(TOKEN, httpx.MockTransport(lambda _: answer()))
    assert run(c.create_message("999999999999999999", {"content": "x"})) == ""


def test_an_unreadable_2xx_is_still_an_error_where_the_answer_is_needed():
    for answer, reason in ((httpx.Response(200, html="<html>"), "discord_malformed"),
                           (httpx.Response(200, stream=BrokenBody()), "discord_network")):
        with pytest.raises(Retryable) as exc:
            run(DiscordClient(TOKEN, httpx.MockTransport(lambda _: answer)).get_application())
        assert exc.value.reason == reason
    with pytest.raises(Retryable) as exc:  # not accepted: a broken body changes nothing
        run(DiscordClient(TOKEN, httpx.MockTransport(lambda _: httpx.Response(503, stream=BrokenBody())))
            .create_message("999999999999999999", {"content": "x"}))
    assert exc.value.reason == "discord_network"


# ── Discord signatures (D3) ─────────────────────────────────────────────────

def keypair():
    private = Ed25519PrivateKey.generate()
    return private, private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()


def signed(private, body: bytes, ts: int) -> tuple[str, str]:
    return private.sign(str(ts).encode() + body).hex(), str(ts)


def test_discord_signature():
    private, public = keypair()
    body, now = b'{"type":1}', int(time.time())
    sig, ts = signed(private, body, now)
    assert verify_discord(public, sig, ts, body, now)
    assert not verify_discord(public, sig, ts, body + b" ", now)                     # tampered
    assert not verify_discord(public, sig, ts, body, now + 301)                      # replayed later (> 5 min)
    other, _ = keypair()
    assert not verify_discord(public, signed(other, body, now)[0], ts, body, now)    # another key
    assert not verify_discord(public, "zz", ts, body, now) and not verify_discord(public, None, ts, body, now)
    assert not verify_discord(public, sig, "not-a-number", body, now)


# ── the notification job ────────────────────────────────────────────────────

class FakeRepo:
    def __init__(self, d=None, mods=()):
        self.d, self.mods = d, list(mods)
        self.rows, self.callbacks, self.notified, self.gave_up = {}, [], [], []

    async def notify_context(self, did):
        return self.d

    async def moderators(self, sid):
        return self.mods

    async def ensure_deliveries(self, did, sid, targets):
        for t in targets:
            key = (t.platform, t.target_kind, t.target_id)
            self.rows.setdefault(key, {"id": str(uuid.uuid4()), "moderator_id": t.moderator_id, "platform": t.platform,
                                       "target_kind": t.target_kind, "target_id": t.target_id, "status": "pending"})
        return list(self.rows.values())

    async def mark_delivery(self, delivery_id, status, *, reason=None, message_id=None):
        for row in self.rows.values():
            if row["id"] == delivery_id:
                row.update(status=status, reason=reason)

    async def create_callback(self, platform, **kw):
        self.callbacks.append((platform, kw))
        return "m:" + new_callback_id()

    async def mark_notified(self, cur, did):
        self.notified.append(did)

    async def give_up(self, cur, did, reason):
        self.gave_up.append((did, reason))


def job():
    return Job(str(uuid.uuid4()), "moderator_notify", DID, {"donation_id": DID}, 1, 5, "w1", False)


def handler(repo, *, tg=None, dc=None, enabled=True, recipients=None, creators=None, store=None):
    return ModeratorNotifyHandler(repo, telegram=tg, discord=dc, enabled=enabled, recipients=recipients,
                                  frontend_url=FRONT, public_base=BASE, creators=creators, store=store)


def sends(results):
    """A Telegram mock answering each send with the next result (status code)."""
    sent = []

    def h(request):
        body = json.loads(request.content)
        sent.append(body)
        status = results.pop(0) if results else 200
        return httpx.Response(status, json={"ok": status == 200, "result": {"message_id": len(sent)}})
    return TelegramClient(TOKEN, httpx.MockTransport(h)), sent


def finish(done, repo):
    if done.effects:
        run(done.effects(None))
    return done.result


@pytest.mark.parametrize("d, reason", [
    (donation(mod_notified=True), "already_notified"), (donation(payment_status="pending"), "not_eligible"),
    (donation(moderation_status="rejected"), "not_eligible"), (donation(too_old=True), "too_old"),
])
def test_job_skips(d, reason):
    repo = FakeRepo(d, [moderator()])
    tg, sent = sends([])
    assert finish(run(handler(repo, tg=tg).run(job())), repo)["reason"] == reason and sent == []


def test_disabled_bots_send_nothing_but_finish():
    repo = FakeRepo(donation(), [moderator()])
    tg, sent = sends([])
    result = finish(run(handler(repo, tg=tg, enabled=False).run(job())), repo)
    assert result["reason"] == "bots_disabled" and sent == [] and repo.notified == [DID]


def test_telegram_dm_with_permission_buttons():
    m = moderator(can_ban=False)
    repo = FakeRepo(donation(), [m, moderator(telegram_user_id="not-a-number", discord_user_id=None)])
    tg, sent = sends([])
    result = finish(run(handler(repo, tg=tg).run(job())), repo)
    assert result["sent"] == 1 and len(sent) == 1 and repo.notified == [DID]
    buttons = [b.get("callback_data") for row in sent[0]["reply_markup"]["inline_keyboard"] for b in row]
    assert len([b for b in buttons if b]) == 3  # approve, reject, hide (no ban)
    assert all(kw["recipient_id"] == "111111111" and kw["moderator_id"] == m["id"] for _, kw in repo.callbacks)
    assert "<b>x</b>" not in sent[0]["text"]


def test_allowlist_outside_production():
    repo = FakeRepo(donation(), [moderator(), moderator(telegram_user_id="333333333")])
    tg, sent = sends([])
    result = finish(run(handler(repo, tg=tg, recipients=frozenset({"333333333"})).run(job())), repo)
    assert result["sent"] == 1 and result["skipped"] == 1 and [s["chat_id"] for s in sent] == [333333333]
    assert {r["reason"] for r in repo.rows.values() if r["status"] == "skipped"} == {"not_allowlisted"}
    repo2 = FakeRepo(donation(), [moderator()])
    tg2, sent2 = sends([])
    finish(run(handler(repo2, tg=tg2, recipients=frozenset()).run(job())), repo2)
    assert sent2 == []  # an empty allowlist sends nothing at all


def test_creator_allowlist_outside_production():
    repo = FakeRepo(donation(), [moderator()])
    tg, sent = sends([])
    result = finish(run(handler(repo, tg=tg, creators=frozenset({"authtest-p11-bots"})).run(job())), repo)
    assert result["reason"] == "creator_not_allowlisted" and sent == [] and repo.rows == {} and repo.callbacks == []
    assert repo.notified == [DID]  # finished for good: never re-notified later
    for creators in (frozenset(), frozenset({"x"})):
        repo2 = FakeRepo(donation(), [moderator()])
        tg2, sent2 = sends([])
        finish(run(handler(repo2, tg=tg2, creators=creators).run(job())), repo2)
        assert sent2 == []
    repo3 = FakeRepo(donation(streamer_slug="AuthTest-P11-Bots"), [moderator()])
    tg3, sent3 = sends([])
    assert finish(run(handler(repo3, tg=tg3, creators=frozenset({"authtest-p11-bots"})).run(job())), repo3)["sent"] == 1


@pytest.mark.parametrize("case", ["signed", *NO_MEDIA])
def test_job_sends_the_signed_url_or_no_media_button(case, caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.WARNING, logger="httpx")
    store = media_store() if case == "signed" else NO_MEDIA[case]
    repo = FakeRepo(donation(voice_message_url=VOICE_URL), [moderator()])
    tg, sent = sends([])
    assert finish(run(handler(repo, tg=tg, store=store).run(job())), repo)["sent"] == 1
    buttons = [b for row_ in sent[0]["reply_markup"]["inline_keyboard"] for b in row_]
    urls = [b["url"] for b in buttons if "url" in b]
    expected = [store.presign_get(VOICE_URL, expires_in=3600)] if case == "signed" else []
    assert urls == [*expected, DASHBOARD[0][1]] and VOICE_URL not in json.dumps(sent)
    labels = [b["text"] for b in buttons if "callback_data" in b]
    assert labels == (["✅ Approve"] if case == "signed" else []) + ["❌ Reject", "🙈 Hide Msg"]
    assert "r2.example.test" not in "".join(r.getMessage() + str(r.__dict__) for r in caplog.records)


def test_transient_failure_retries_only_the_pending_recipient():
    repo = FakeRepo(donation(), [moderator(), moderator(telegram_user_id="333333333")])
    tg, sent = sends([200, 502])
    with pytest.raises(Retryable):
        run(handler(repo, tg=tg).run(job()))
    assert sorted(r["status"] for r in repo.rows.values()) == ["pending", "sent"] and repo.notified == []
    tg2, sent2 = sends([])
    result = finish(run(handler(repo, tg=tg2).run(job())), repo)
    assert len(sent2) == 1 and sent2[0]["chat_id"] == 333333333 and repo.notified == [DID]
    assert result["sent"] == 2  # the earlier delivery (not re-sent) + the retried one


@pytest.mark.parametrize("off, stays", [("telegram", "discord"), ("discord", "telegram")])
def test_a_retry_sends_nothing_to_a_platform_switched_off_since(off, stays):
    """A delivery stored while the platform was on: its retry must not show the donation there."""
    repo = FakeRepo(donation(discord_moderation_channel_id="222222222222222222"),
                    [moderator(discord_user_id="444444444444444444")])

    def clients(status):
        calls = {"telegram": 0, "discord": 0}

        def h(platform):
            def respond(_):
                calls[platform] += 1
                return httpx.Response(status, json={"ok": status == 200, "id": "5", "result": {"message_id": 1}})
            return httpx.MockTransport(respond)
        return calls, {"tg": TelegramClient(TOKEN, h("telegram")), "dc": DiscordClient(TOKEN, h("discord"))}
    calls, both = clients(502)
    with pytest.raises(Retryable):
        run(handler(repo, **both).run(job()))
    assert calls == {"telegram": 1, "discord": 1} and {r["status"] for r in repo.rows.values()} == {"pending"}
    repo.d[f"{off}_enabled"] = False
    calls, both = clients(200)
    result = finish(run(handler(repo, **both).run(job())), repo)
    assert calls == {off: 0, stays: 1} and result["sent"] == 1 and result["skipped"] == 1 and repo.notified == [DID]
    assert {r["platform"]: (r["status"], r["reason"]) for r in repo.rows.values()} == {
        off: ("skipped", "platform_disabled"), stays: ("sent", None)}


def test_permanent_failure_is_per_recipient():
    repo = FakeRepo(donation(), [moderator(), moderator(telegram_user_id="333333333")])
    tg, _ = sends([403, 200])
    result = finish(run(handler(repo, tg=tg).run(job())), repo)
    assert result["failed"] == 1 and result["sent"] == 1 and repo.notified == [DID]


def test_fallback_gives_up():
    repo = FakeRepo(donation(), [])
    effects = run(handler(repo).fallback(job(), "telegram_server_error"))
    run(effects(None))
    assert repo.gave_up == [(DID, "telegram_server_error")]


def test_discord_channel_or_dms():
    mods = [moderator(), moderator(discord_user_id="555555555555555555", can_ban=True)]
    h = handler(FakeRepo(), dc=object())
    assert h.targets(donation(discord_moderation_channel_id="777777777777777777"), mods) == \
        [Target("discord", "channel", "777777777777777777", None)]
    assert [t.target_id for t in h.targets(donation(), mods)] == ["222222222222222222", "555555555555555555"]
    assert h.targets(donation(discord_enabled=False, telegram_enabled=False), mods) == []


# ── the Telegram webhook ────────────────────────────────────────────────────

class Nonces:
    def __init__(self):
        self.seen = set()

    async def insert(self, nonce, user_id, expires_at):
        if nonce in self.seen:
            raise NonceReplayError(nonce)
        self.seen.add(nonce)


class Limiter:
    def __init__(self, allow=True):
        self.allow, self.hits = allow, []

    async def hit_rate_limit(self, key, bucket, limit, window):
        self.hits.append((key, bucket))
        return self.allow


class Moderation:
    def __init__(self, result=("pending", Step("applied", "approved", True, approve=True), {}), error=None):
        self.result, self.error, self.calls = result, error, []

    async def moderate(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.error:
            raise self.error
        return self.result


class BotRepo:
    def __init__(self, row=None, mod=None, assignments=()):
        self.row, self.mod, self.assignments, self.callbacks = row, mod, list(assignments), []
        self.assignment_calls = []

    async def callback(self, platform, short_id):
        return self.row

    async def moderator_for(self, platform, sid, user_id):
        return self.mod if self.mod and (self.mod.get("telegram_user_id") == user_id or
                                         self.mod.get("discord_user_id") == user_id) else None

    async def telegram_assignments(self, user_id, active_only=True, slugs=None):
        self.assignment_calls.append((active_only, slugs))
        rows = [m for m in self.assignments if active_only is False or m["is_active"]]
        return rows[:MAX_ASSIGNMENTS + 1]  # as the SQL: one row more than the commands show

    async def pending_count(self, sid):
        return 3

    async def pending_donations(self, sid, limit=5):
        return [donation()]

    async def recent_donations(self, sid, limit=5):
        return [dict(donor_name=HOSTILE_NAME, amount=Decimal("10"), currency="INR", message=MESSAGE,
                     message_visible=False, created_at=datetime.now(UTC))]

    async def create_callback(self, platform, **kw):
        self.callbacks.append(kw)
        return "m:" + new_callback_id()


def tbot(repo, *, moderation=None, limiter=None, recipients=None, sent=None, creators=None, store=None):
    def h(request):
        if sent is not None:
            sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})
    return TelegramBot(secret=SECRET, client=TelegramClient(TOKEN, httpx.MockTransport(h)), repo=repo,
                       moderation=moderation or Moderation(), nonces=Nonces(), limiter=limiter or Limiter(),
                       recipients=recipients, frontend_url=FRONT, public_base=BASE, creators=creators, store=store)


def callback_update(update_id=1, user="111111111", data=None, chat=None):
    return json.dumps({"update_id": update_id, "callback_query": {
        "id": "cbq1", "from": {"id": int(user)}, "data": data or "m:" + "A" * 16,
        "message": {"message_id": 5, "chat": {"id": int(chat or user), "type": "private"}, "text": "card"}}}).encode()


def row(**kw):
    r = dict(short_id="A" * 16, donation_id=DID, streamer_id=SID, action_type="approve", recipient_id="111111111",
             moderator_id=str(uuid.uuid4()), expired=False)
    r.update(kw)
    return r


def test_telegram_secret():
    bot = tbot(BotRepo())
    assert bot.authentic(SECRET) and not bot.authentic(None) and not bot.authentic("") and not bot.authentic(SECRET + "x")


def test_telegram_approve_through_the_shared_core():
    mod = moderator()
    moderation = Moderation()
    status, body = run(tbot(BotRepo(row(), mod), moderation=moderation).handle(callback_update()))
    assert status == 200 and body["method"] == "answerCallbackQuery" and "Approved by Mod <i>" in body["text"]
    (args, kwargs), = moderation.calls
    assert args == (SID, DID, "approve") and kwargs["bot"].platform == "telegram"
    assert kwargs["bot"].moderator_id == mod["id"] and kwargs["bot"].platform_user_id == "111111111"


@pytest.mark.parametrize("repo_row, mod, data, user, expected", [
    (None, moderator(), None, "111111111", "Invalid or expired"),
    (row(expired=True), moderator(), None, "111111111", "expired"),
    (row(), moderator(), "a_ABCDEFGH", "111111111", "Invalid or expired"),            # legacy format refused
    (row(), moderator(), "approve_" + DID + "_ankit_donations", "111111111", "Invalid or expired"),
    (row(recipient_id="999"), moderator(), None, "111111111", "not sent to you"),
    (row(), None, None, "111111111", "not a registered moderator"),
    (row(), moderator(telegram_enabled=False), None, "111111111", "disabled"),
    (row(), moderator(role="viewer"), None, "111111111", "No permission"),
    (row(action_type="ban_donor"), moderator(can_ban=False), None, "111111111", "No permission"),
    (row(action_type="replay"), moderator(role="owner"), None, "111111111", "No permission"),  # no bot replay
])
def test_telegram_refusals(repo_row, mod, data, user, expected):
    moderation = Moderation()
    _, body = run(tbot(BotRepo(repo_row, mod), moderation=moderation).handle(callback_update(user=user, data=data)))
    assert expected in body["text"] and moderation.calls == []


def test_telegram_button_for_a_creator_outside_the_allowlist_never_moderates():
    moderation = Moderation()
    bot = tbot(BotRepo(row(), moderator()), moderation=moderation, creators=frozenset({"authtest-p11-bots"}))
    _, body = run(bot.handle(callback_update()))
    assert "Invalid or expired" in body["text"] and moderation.calls == []
    allowed = tbot(BotRepo(row(), moderator(streamer_slug="authtest-p11-bots")), moderation=moderation,
                   creators=frozenset({"authtest-p11-bots"}))
    run(allowed.handle(callback_update(update_id=2)))
    assert len(moderation.calls) == 1


@pytest.mark.parametrize("text", ["/pending", "/recent", "/stats", "/status", "/settings"])
def test_commands_only_cover_allowlisted_creators(text):
    real, synthetic = moderator(streamer_name="Real Creator"), moderator(
        streamer_slug="authtest-p11-bots", streamer_name="P11 Bots Test", id=str(uuid.uuid4()))
    for creators, expect_real, expect_synthetic in ((frozenset({"authtest-p11-bots"}), False, True),
                                                     (frozenset(), False, False), (None, True, True)):
        sent, repo = [], BotRepo(assignments=[real, synthetic])
        run(tbot(repo, sent=sent, creators=creators).handle(command(text)))
        out = "\n".join(m["text"] for m in sent)
        assert ("Real Creator" in out) is expect_real and ("P11 Bots Test" in out) is expect_synthetic, (creators, out)
        if not expect_real:  # no live button for a creator outside the allowlist
            assert all(kw["streamer_id"] != real["streamer_id"] or kw["moderator_id"] != real["id"]
                       for kw in repo.callbacks)
        if creators == frozenset():
            assert repo.callbacks == [] and all("reply_markup" not in m for m in sent)


def many_creators(n):
    """n creators the user moderates, named so that name order is creator number order."""
    return [moderator(id=str(uuid.uuid4()), streamer_id=str(uuid.uuid4()), streamer_slug=f"creator-{i:02d}",
                      streamer_name=f"Creator {i:02d}") for i in range(1, n + 1)]


@pytest.mark.parametrize("text, marker", [("/pending", "Pending</b>"), ("/recent", "Recent Donations - "),
                                          ("/stats", "Stats - "), ("/status", "🎮 <b>"), ("/settings", "Streamer: ")])
def test_commands_cover_more_than_ten_creators(text, marker):
    sent, repo = [], BotRepo(assignments=many_creators(11))
    run(tbot(repo, sent=sent).handle(command(text)))
    out = "\n".join(m["text"] for m in sent)
    assert all(f"Creator {i:02d}" in out for i in range(1, 12)), out  # the 11th creator is included
    assert "more than" not in out
    assert repo.assignment_calls == [(text != "/status", None)]  # /status also lists inactive assignments


def test_commands_say_when_the_creator_list_is_cut():
    sent = []
    run(tbot(BotRepo(assignments=many_creators(MAX_ASSIGNMENTS + 5)), sent=sent).handle(command("/stats")))
    assert f"more than {MAX_ASSIGNMENTS} creators" in sent[0]["text"]
    stats = [m["text"] for m in sent if "Stats - " in m["text"]]
    assert len(stats) == MAX_ASSIGNMENTS and f"Creator {MAX_ASSIGNMENTS:02d}" in stats[-1]


def test_creator_allowlist_is_passed_to_the_lookup():
    repo = BotRepo(assignments=many_creators(3))
    run(tbot(repo, creators=frozenset({"creator-02"})).handle(command("/stats")))
    assert repo.assignment_calls == [(True, frozenset({"creator-02"}))]


def test_telegram_not_paid_and_unchanged():
    _, body = run(tbot(BotRepo(row(), moderator()), moderation=Moderation(error=NotPaid())).handle(callback_update()))
    assert "not paid" in body["text"]
    unchanged = Moderation(result=("approved", Step("unchanged", "approved", True), {}))
    _, body = run(tbot(BotRepo(row(), moderator()), moderation=unchanged).handle(callback_update(update_id=2)))
    assert "No change" in body["text"]


def test_telegram_hidden_approve_is_an_approve_only_while_the_text_is_hidden():
    moderation = Moderation()
    for stored, flag in (("approve_hidden", True), ("approve", False)):
        run(tbot(BotRepo(row(action_type=stored), moderator()), moderation=moderation).handle(callback_update()))
        args, kwargs = moderation.calls.pop()
        assert args == (SID, DID, "approve") and kwargs["only_if_hidden"] is flag


def test_telegram_hidden_approve_needs_the_approve_permission():
    moderation = Moderation()
    bot = tbot(BotRepo(row(action_type="approve_hidden"), moderator(can_approve=False)), moderation=moderation)
    assert "No permission" in run(bot.handle(callback_update()))[1]["text"] and moderation.calls == []


def test_telegram_refuses_when_the_text_was_made_visible_and_keeps_the_buttons():
    sent = []
    bot = tbot(BotRepo(row(action_type="approve_hidden"), moderator()), sent=sent,
               moderation=Moderation(error=TextShown()))
    for update_id in (1, 2):  # a second press is refused too
        answer = run(bot.handle(callback_update(update_id=update_id)))[1]["text"]
        assert "message has changed" in answer and "/pending" in answer
    assert sent == []  # the clicked message is not edited: nothing was decided


def test_telegram_duplicate_updates_are_ignored():
    moderation = Moderation()
    bot = tbot(BotRepo(row(), moderator()), moderation=moderation)
    assert run(bot.handle(callback_update(update_id=9)))[1] is not None
    assert run(bot.handle(callback_update(update_id=9))) == (200, None)
    assert len(moderation.calls) == 1


def test_telegram_malformed_bodies():
    bot = tbot(BotRepo())
    assert run(bot.handle(b"not json"))[0] == 400 and run(bot.handle(b'{"x":1}'))[0] == 400
    assert run(bot.handle(b"x" * (256 * 1024 + 1)))[0] == 413


def command(text, user="111111111", chat_type="private", update_id=20):
    return json.dumps({"update_id": update_id, "message": {"message_id": 1, "text": text, "from": {"id": int(user)},
                                                           "chat": {"id": int(user), "type": chat_type}}}).encode()


@pytest.mark.parametrize("text, marker", [("/recent", "Recent Donations - "), ("/stats", "Stats - ")])
def test_recent_and_stats_leave_out_a_creator_whose_telegram_is_off(text, marker):
    on, off = moderator(streamer_name="On Creator"), moderator(
        streamer_name="Off Creator", id=str(uuid.uuid4()), streamer_id=str(uuid.uuid4()), telegram_enabled=False)

    def ask(*assignments):
        sent, repo = [], BotRepo(assignments=assignments)
        asked = []
        recent, count = repo.recent_donations, repo.pending_count

        async def recent_donations(sid, limit=5):
            asked.append(sid)
            return await recent(sid, limit)

        async def pending_count(sid):
            asked.append(sid)
            return await count(sid)
        repo.recent_donations, repo.pending_count = recent_donations, pending_count
        run(tbot(repo, sent=sent).handle(command(text)))
        return [m["text"] for m in sent], asked
    alone = ask(on)
    assert len(alone[0]) == 1 and marker + "On Creator" in alone[0][0]  # switched on: as before
    assert ask(off, on) == alone == ask(on, off)  # only the other one appears, and only it is read
    all_off = (["📴 Telegram moderation is off for your creators."], [])  # once, and nothing is read
    assert ask(off) == ask(off, {**off, "id": str(uuid.uuid4())}) == all_off
    assert "not registered" in ask()[0][0]


def test_stats_never_shows_revenue():
    sent = []
    run(tbot(BotRepo(assignments=[moderator()]), sent=sent).handle(command("/stats")))
    (msg,) = sent
    assert "Pending: 3" in msg["text"] and "Your Actions: 7" in msg["text"]
    assert "Revenue" not in msg["text"] and "₹" not in msg["text"]


def test_commands_escape_and_respect_allowlist_rate_limit_and_private_chats():
    sent = []
    run(tbot(BotRepo(assignments=[moderator()]), sent=sent).handle(command("/recent")))
    assert "<b>x</b>" not in sent[0]["text"] and MESSAGE not in sent[0]["text"]  # hidden message not shown
    sent.clear()
    run(tbot(BotRepo(assignments=[moderator()]), sent=sent).handle(command("/pending")))
    assert any("reply_markup" in s for s in sent)
    for bot_kwargs, text, chat_type in (({"recipients": frozenset({"999"})}, "/start", "private"),
                                        ({"limiter": Limiter(allow=False)}, "/start", "private"),
                                        ({}, "/start", "group")):
        sent.clear()
        run(tbot(BotRepo(), sent=sent, **bot_kwargs).handle(command(text, chat_type=chat_type)))
        assert sent == []


def test_pending_command_sends_the_signed_url():
    class Repo(BotRepo):
        async def pending_donations(self, sid, limit=5):
            return [donation(voice_message_url=VOICE_URL)]

    sent, store = [], media_store()
    run(tbot(Repo(assignments=[moderator()]), sent=sent, store=store).handle(command("/pending")))
    out = json.dumps(sent)
    assert store.presign_get(VOICE_URL, expires_in=3600) in out and VOICE_URL not in out


def test_telegram_logs_nothing_sensitive(caplog):
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.WARNING, logger="httpx")
    bot = tbot(BotRepo(row(), moderator(), assignments=[moderator()]))
    run(bot.handle(callback_update(update_id=30)))
    run(bot.handle(command("/pending", update_id=31)))
    text = "\n".join(r.getMessage() + str(r.__dict__) for r in caplog.records)
    for value in (TOKEN, SECRET, MESSAGE, HOSTILE_NAME, "111111111", "update_id", "callback_query"):
        assert value not in text


# ── the Discord interactions endpoint ───────────────────────────────────────

def dbot(repo, public, moderation=None, creators=None):
    return DiscordBot(public_key=public, repo=repo, moderation=moderation or Moderation(), nonces=Nonces(),
                      creators=creators)


def interaction(user="222222222222222222", channel="777777777777777777", custom_id=None, iid="1001"):
    return json.dumps({"type": 3, "id": iid, "channel_id": channel, "member": {"user": {"id": user}},
                       "data": {"custom_id": custom_id or "m:" + "B" * 16}}).encode()


def call(bot, private, body, ts=None):
    sig, ts = signed(private, body, ts or int(time.time()))
    return run(bot.handle(body, sig, ts))


def test_discord_ping_and_signature():
    private, public = keypair()
    bot = dbot(BotRepo(), public)
    assert call(bot, private, b'{"type":1}') == (200, {"type": 1})
    assert run(bot.handle(b'{"type":1}', "00" * 64, str(int(time.time()))))[0] == 401
    other, _ = keypair()
    assert call(bot, other, b'{"type":1}')[0] == 401
    assert call(bot, private, b'{"type":1}', ts=int(time.time()) - 600)[0] == 401


def test_discord_channel_button_approve():
    private, public = keypair()
    moderation = Moderation()
    bot = dbot(BotRepo(row(recipient_id="777777777777777777", moderator_id=None), moderator()), public, moderation)
    status, body = call(bot, private, interaction())
    assert status == 200 and body["type"] == 7 and body["data"]["components"] == []
    assert body["data"]["allowed_mentions"] == {"parse": []} and "Approved by" in body["data"]["content"]
    (args, kwargs), = moderation.calls
    assert kwargs["bot"].platform == "discord" and kwargs["bot"].platform_user_id == "222222222222222222"
    assert call(bot, private, interaction())[1]["data"]["flags"] == 64 and len(moderation.calls) == 1  # duplicate id


@pytest.mark.parametrize("repo_row, mod, user, channel, expected", [
    (row(recipient_id="777777777777777777", moderator_id=None), moderator(), "222222222222222222",
     "888888888888888888", "not valid here"),                                         # channel button elsewhere
    (row(recipient_id="555555555555555555"), moderator(), "222222222222222222", "1", "not sent to you"),  # DM button
    (row(recipient_id="777777777777777777", moderator_id=None), None, "222222222222222222", "777777777777777777",
     "not a registered moderator"),
    (row(recipient_id="777777777777777777", moderator_id=None, action_type="ban_donor"), moderator(can_ban=False),
     "222222222222222222", "777777777777777777", "permission"),
    (row(recipient_id="777777777777777777", moderator_id=None), moderator(discord_enabled=False),
     "222222222222222222", "777777777777777777", "disabled"),
    (row(recipient_id="777777777777777777", moderator_id=None, expired=True), moderator(), "222222222222222222",
     "777777777777777777", "expired"),
])
def test_discord_refusals_are_ephemeral_and_never_moderate(repo_row, mod, user, channel, expected):
    private, public = keypair()
    moderation = Moderation()
    status, body = call(dbot(BotRepo(repo_row, mod), public, moderation), private,
                        interaction(user=user, channel=channel, iid=str(int(time.time() * 1000))))
    assert status == 200 and body["type"] == 4 and body["data"]["flags"] == 64 and expected in body["data"]["content"]
    assert moderation.calls == []


def test_discord_button_for_a_creator_outside_the_allowlist_never_moderates():
    private, public = keypair()
    moderation = Moderation()
    bot = dbot(BotRepo(row(recipient_id="222222222222222222"), moderator()), public, moderation,
               creators=frozenset({"authtest-p11-bots"}))
    status, body = call(bot, private, interaction(iid="3003"))
    assert status == 200 and body["type"] == 4 and body["data"]["flags"] == 64 and moderation.calls == []


def test_discord_hidden_approve():
    private, public = keypair()
    stored = row(recipient_id="777777777777777777", moderator_id=None, action_type="approve_hidden")
    moderation = Moderation()
    call(dbot(BotRepo(stored, moderator()), public, moderation), private, interaction(iid="4001"))
    (args, kwargs), = moderation.calls
    assert args == (SID, DID, "approve") and kwargs["only_if_hidden"] is True
    denied = Moderation()
    bot = dbot(BotRepo(stored, moderator(can_approve=False)), public, denied)
    _, body = call(bot, private, interaction(iid="4002"))
    assert "permission" in body["data"]["content"] and denied.calls == []
    bot = dbot(BotRepo(stored, moderator()), public, Moderation(error=TextShown()))
    for iid in ("4003", "4004"):
        _, body = call(bot, private, interaction(iid=iid))
        assert body["type"] == 4 and body["data"]["flags"] == 64  # only the presser sees it; the post stays
        assert "message has changed" in body["data"]["content"] and "dashboard" in body["data"]["content"]


class ScriptedDb:
    """The connection DashboardRepository.moderate uses: one donation; records every statement and the outcome."""

    def __init__(self, **kw):
        self.donation = dict(id=DID, donor_name="Asha", amount_inr=100, payment_status="success",
                             moderation_status="pending", message_visible=True, realtime_emit=True) | kw
        self.sql, self.rolled_back = [], None

    def __call__(self):
        return self

    def transaction(self):
        return self

    def cursor(self, **kw):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, kind, exc, tb):
        self.rolled_back = kind is not None

    async def execute(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))

    async def fetchone(self):
        return self.donation


def approve(db, **kw):
    return run(DashboardRepository(db).moderate(SID, DID, "approve", actor_user_id=None, actor_label="Mod", notes=None,
                                                bot=BotActor("telegram", str(uuid.uuid4()), "111111111"), **kw))


def test_the_core_refuses_a_hidden_approve_once_the_text_is_visible_and_writes_nothing():
    db = ScriptedDb(message_visible=True)
    for _ in range(2):
        with pytest.raises(TextShown):
            approve(db, only_if_hidden=True)
        assert db.rolled_back
    assert len(db.sql) == 2 and all(s.startswith("SELECT") and s.endswith("FOR UPDATE") for s, _ in db.sql)


@pytest.mark.parametrize("visible, only_if_hidden", [(False, True), (True, False), (False, False)])
def test_the_core_approves_otherwise_and_audits_approve(visible, only_if_hidden):
    db = ScriptedDb(message_visible=visible)
    step = approve(db, only_if_hidden=only_if_hidden)[1]
    assert step == Step("applied", "approved", visible, approve=True, totals_delta=1)
    audit, = [params for sql, params in db.sql if sql.startswith("INSERT INTO public.moderation_actions")]
    assert "approve" in audit and "approve_hidden" not in audit


def test_a_hidden_approve_on_a_donation_someone_else_approved_is_unchanged():
    db = ScriptedDb(message_visible=True, moderation_status="approved")
    assert approve(db, only_if_hidden=True)[1].result == "unchanged"


def test_discord_unchanged_is_reported_honestly():
    private, public = keypair()
    unchanged = Moderation(result=("approved", Step("unchanged", "approved", True), {}))
    bot = dbot(BotRepo(row(recipient_id="777777777777777777", moderator_id=None), moderator()), public, unchanged)
    _, body = call(bot, private, interaction(iid="2002"))
    assert body["type"] == 4 and "No change" in body["data"]["content"]


def test_creator_allowlist_setting():
    from app.core.config import Settings
    assert Settings(db_enabled=False, _env_file=None).bot_creators == frozenset()  # unset outside production: nobody
    assert Settings(db_enabled=False, _env_file=None,
                    bot_creator_allowlist=" AuthTest-P11-Bots ,,x ").bot_creators == {"authtest-p11-bots", "x"}
    prod = Settings(db_enabled=False, _env_file=None, app_env="production", db_label="PRODUCTION",
                    bot_creator_allowlist="authtest-p11-bots")
    assert prod.bot_creators is None and prod.bot_recipients is None  # production: no restriction
