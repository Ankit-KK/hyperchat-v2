"""G7 against the database: which creators the revalidation loop sees as changed (the frontend is mocked in
test_revalidate_units)."""

import asyncio

from app.cli import connection_factory
from app.core.config import Settings
from app.public.revalidate import Revalidator
from tests.integration import DOMAIN, fixture_db, make_streamer, make_user, owned_creator, requires_db

pytestmark = requires_db
S = "/api/v1/dashboard/streamers"


def changed() -> dict:
    loop = Revalidator(connection_factory(Settings()), None, url="", secret="", poll_seconds=1)
    rows, now = asyncio.run(loop._changed())
    assert now is not None
    return dict(rows)


def backdate(sid: str) -> None:
    """As if the creator last changed an hour ago (the updated_at trigger off for this one statement)."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.streamers DISABLE TRIGGER USER")
        conn.execute("UPDATE public.streamers SET updated_at = now() - interval '1 hour' WHERE id = %s", (sid,))
        conn.execute("ALTER TABLE public.streamers ENABLE TRIGGER USER")


def test_a_new_or_changed_creator_is_seen_and_an_unchanged_one_is_not(app):
    sid = make_streamer("authtest-rv-a")
    assert "authtest-rv-a" in changed()
    backdate(sid)
    assert "authtest-rv-a" not in changed()
    with fixture_db() as conn:  # e.g. an admin suspension, a new image, a renamed creator: any write to the row
        conn.execute("UPDATE public.streamers SET streamer_name = 'Renamed' WHERE id = %s", (sid,))
    assert "authtest-rv-a" in changed()


def test_a_soundboard_terms_change_is_seen(app):
    owner = make_user("tnc-rv" + DOMAIN)
    sid = make_streamer("authtest-rv-tnc", user_id=owner)
    backdate(sid)
    assert "authtest-rv-tnc" not in changed()
    with fixture_db() as conn:  # the creator accepts the soundboard terms (the public soundboard switch)
        conn.execute("INSERT INTO public.soundboard_tnc_acceptances (streamer_slug, streamer_id, user_id) "
                     "VALUES ('authtest-rv-tnc', %s, %s)", (sid, owner))
    assert "authtest-rv-tnc" in changed()


def test_a_voice_tier_only_change_marks_the_creator_changed(app):
    sid, headers = owned_creator(app, "authtest-rv-tier")
    backdate(sid)
    assert "authtest-rv-tier" not in changed()
    r = app.patch(f"{S}/authtest-rv-tier/settings", headers=headers,
                  json={"voice_tiers": [{"min_amount": 200, "max_duration_seconds": 10},
                                        {"min_amount": 1000, "max_duration_seconds": 30}]})  # as test_pricing_settings
    assert r.status_code == 200 and r.json()["changed"] == ["voice_tiers"], r.text
    assert "authtest-rv-tier" in changed()
