"""SRP-RAW-URLS: the donation lists, the moderation queue and the moderation result say that media exists (has_*), never
where it is stored. The four old names carry only the word "stored" or null, for pages opened before has_*."""

from typing import Literal

import pytest
from pydantic import TypeAdapter, ValidationError

from app.dashboard.models import DonationItem, QueueItem
from app.routers.admin_reads import AdminDonationItem
from tests.integration import (DOMAIN, csrf_headers, fixture_db, login, make_donation, make_streamer, make_user,
                               new_browser, requires_db)

S = "/api/v1/dashboard/streamers"
BASE = "https://pub-authtest.r2.dev"
SLUG = "authtest-rawurls"
STORED = {"voice_message_url": f"{BASE}/voice-messages/{SLUG}_1.webm", "tts_audio_url": f"{BASE}/generated-audio/1.mp3",
          "hypersound_url": f"{BASE}/hypersounds/horn.mp3", "media_url": f"{BASE}/donation-media/{SLUG}_1.png"}
HAS = ("has_voice", "has_tts", "has_hypersound", "has_media")
TRACES = ("://", "r2.dev", "voice-messages", "generated-audio", "hypersounds/", "donation-media")


@pytest.mark.parametrize("model", [DonationItem, QueueItem, AdminDonationItem])
def test_an_old_field_can_hold_nothing_but_the_word_stored_or_null(model):
    assert {name for name in model.model_fields if name.endswith("_url")} == set(STORED)
    for name, address in STORED.items():
        field = model.model_fields[name]
        assert field.annotation == Literal["stored"] | None and field.is_required()
        for value in (address, "", "Stored", True):
            with pytest.raises(ValidationError):
                TypeAdapter(field.annotation).validate_python(value)
    assert all(model.model_fields[name].annotation is bool and model.model_fields[name].is_required() for name in HAS)


def _old(row: dict) -> list:
    return [row[column] for column in STORED]


def _store(donation_id: str, **urls) -> None:
    with fixture_db() as conn:
        conn.execute(f"UPDATE public.donations SET {', '.join(f'{c} = %s' for c in urls)} WHERE id = %s",
                     (*urls.values(), donation_id))


@requires_db
@pytest.mark.parametrize("who", ["owner", "linked", "admin"])
def test_no_answer_names_the_storage_and_every_flag_is_a_boolean(app, who):
    """The creator, a linked account (it moderates like the owner) and an administrator. Telegram and Discord
    moderators have no dashboard session: no answer of the API gives them these rows."""
    sid = make_streamer(SLUG, user_id=make_user("owner" + DOMAIN))
    make_user("linked" + DOMAIN, streamer_id=sid)
    make_user("admin" + DOMAIN, role="admin")
    full, bare = (make_donation(sid, 100, moderation="approved") for _ in range(2))
    _store(full, **STORED, media_type="image")
    _store(bare, voice_message_url="")  # an empty address is no file
    single = {}
    for column, flag in zip(STORED, HAS):  # each flag follows its own column
        single[make_donation(sid, 100, moderation="approved")] = flag
        _store(list(single)[-1], **{column: STORED[column]})
    browser = new_browser(app)
    signed = login(browser, who + DOMAIN)
    assert signed.status_code == 200, signed.text

    answers = [browser.get(f"{S}/{SLUG}/donations"), browser.get(f"{S}/{SLUG}/moderation/queue?status=all")]
    if who == "admin":
        answers.append(browser.get("/api/v1/admin/donations", params={"streamer": SLUG}))
    for r in answers:
        assert r.status_code == 200, r.text
        assert not [t for t in TRACES if t in r.text], r.text
        rows = {d["donation_id"]: d for d in r.json()["donations"]}
        assert set(rows) == {full, bare, *single}
        assert [rows[full][f] for f in HAS] == [True] * 4 and [rows[bare][f] for f in HAS] == [False] * 4
        assert _old(rows[full]) == ["stored"] * 4 and _old(rows[bare]) == [None] * 4
        for did, flag in single.items():
            assert {f: rows[did][f] for f in HAS} == {f: f == flag for f in HAS}
            assert _old(rows[did]) == ["stored" if f == flag else None for f in HAS]
    r = browser.post(f"{S}/{SLUG}/donations/{full}/moderation", json={"action": "hide_message"},
                     headers=csrf_headers(signed))
    assert r.status_code == 200, r.text
    assert not [t for t in TRACES if t in r.text], r.text
    assert [r.json()["donation"][f] for f in HAS] == [True] * 4 and _old(r.json()["donation"]) == ["stored"] * 4
