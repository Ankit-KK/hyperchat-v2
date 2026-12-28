"""T19 creator display-name edit (D-M8 PUT .../name, owner decision D-M2a) through the real app against a scratch
database: owner and admin only, validation, name moderation, the audit row, and 3 changes per rolling 30 days."""

import asyncio

import pytest

from app.audio import moderation as mod
from app.cli import connection_factory
from app.core.config import Settings
from app.dashboard.repository import DashboardRepository
from tests.integration import (
    DOMAIN,
    csrf_headers,
    db,
    fixture_db,
    login,
    make_streamer,
    make_user,
    new_browser,
    owned_creator,
    requires_db,
    signed_in,
)
from tests.stepup.test_stepup_db import with_passkey

pytestmark = requires_db
S = "/api/v1/dashboard/streamers"


def _name(sid: str) -> str:
    with db() as conn:
        return conn.execute("SELECT streamer_name FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]


def _audit(sid: str) -> list[tuple]:
    with db() as conn:
        return conn.execute("SELECT old_name, new_name, actor_user_id::text, actor_via FROM "
                            "public.streamer_name_changes WHERE streamer_id = %s ORDER BY id", (sid,)).fetchall()


def test_the_owner_renames_and_an_audit_row_is_written(app):
    sid, h = owned_creator(app, "authtest-name1", email="name1-owner" + DOMAIN)
    with db() as conn:
        owner = conn.execute("SELECT user_id::text FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]
        before = conn.execute("SELECT updated_at, streamer_slug FROM public.streamers WHERE id = %s",
                              (sid,)).fetchone()
        before_path = conn.execute("SELECT custom_page_path FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]
    r = app.put(f"{S}/authtest-name1/name", json={"name": "  New \t  Name  "}, headers=h)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    assert r.json() == {"result": "applied", "name": "New Name", "changes_remaining": 2}
    assert _name(sid) == "New Name"
    assert _audit(sid) == [("Auth Test", "New Name", owner, "owner")]
    with db() as conn:
        after = conn.execute("SELECT updated_at, streamer_slug FROM public.streamers WHERE id = %s", (sid,)).fetchone()
        page_path = conn.execute("SELECT custom_page_path FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]
    assert after[1] == before[1] and after[0] > before[0]  # the slug never changes; the page's updated_at moves
    assert app.get(f"{S}/{sid}/settings").json()["name"] == "New Name"
    # T19-2: the creator's URL does not change: the page path is untouched and the public page answers at the same slug
    assert page_path == before_path
    public = app.get("/api/v1/public/streamers/authtest-name1")
    assert public.status_code == 200 and public.json()["name"] == "New Name", public.text

    # the same name again: nothing written, no quota used
    r = app.put(f"{S}/{sid}/name", json={"name": "New Name"}, headers=h)
    assert r.json() == {"result": "unchanged", "name": "New Name", "changes_remaining": 2}
    assert len(_audit(sid)) == 1


def test_three_changes_per_rolling_30_days(app):
    sid, h = owned_creator(app, "authtest-name2", email="name2-owner" + DOMAIN)
    for i, left in ((1, 2), (2, 1), (3, 0)):
        r = app.put(f"{S}/{sid}/name", json={"name": f"Name {i}"}, headers=h)
        assert r.json() == {"result": "applied", "name": f"Name {i}", "changes_remaining": left}, r.text
    r = app.put(f"{S}/{sid}/name", json={"name": "Name 4"}, headers=h)
    assert r.status_code == 429 and r.json()["error"].startswith("The display name can change at most 3"), r.text
    assert _name(sid) == "Name 3" and len(_audit(sid)) == 3
    # the current name is still "unchanged" (200) when the window is used up
    assert app.put(f"{S}/{sid}/name", json={"name": "Name 3"}, headers=h).json()["changes_remaining"] == 0

    with fixture_db() as owner:  # the oldest change leaves the window: one change is available again
        owner.execute("UPDATE public.streamer_name_changes SET created_at = now() - interval '30 days 1 second' "
                      "WHERE id = (SELECT min(id) FROM public.streamer_name_changes WHERE streamer_id = %s)", (sid,))
    r = app.put(f"{S}/{sid}/name", json={"name": "Name 4"}, headers=h)
    assert r.json() == {"result": "applied", "name": "Name 4", "changes_remaining": 0}, r.text


def test_an_admin_renames_and_counts_toward_the_limit(app):
    sid = make_streamer("authtest-name3", user_id=make_user("name3-owner" + DOMAIN))
    admin_h = signed_in(app, "name3-boss" + DOMAIN, role="admin")
    r = with_passkey(app, "PUT", f"{S}/{sid}/name", json={"name": "Admin Fixed"}, headers=admin_h)
    assert r.status_code == 200 and r.json()["changes_remaining"] == 2, r.text
    assert _audit(sid)[0][0:2] == ("Auth Test", "Admin Fixed") and _audit(sid)[0][3] == "admin"


def test_owner_and_admin_changes_share_one_budget_of_three(app):
    """T19-2 (owner 2026-12-03): "Maximum 3 changes per rolling 30 days, including administrator changes"."""
    sid = make_streamer("authtest-name11", user_id=make_user("name11-owner" + DOMAIN))
    owner_b = new_browser(app)
    owner_h = csrf_headers(login(owner_b, "name11-owner" + DOMAIN))
    admin_h = signed_in(app, "name11-boss" + DOMAIN, role="admin")
    r = with_passkey(app, "PUT", f"{S}/{sid}/name", json={"name": "By Admin 1"}, headers=admin_h)
    assert r.json()["changes_remaining"] == 2
    assert owner_b.put(f"{S}/{sid}/name", json={"name": "By Owner"}, headers=owner_h).json()["changes_remaining"] == 1
    r = with_passkey(app, "PUT", f"{S}/{sid}/name", json={"name": "By Admin 2"}, headers=admin_h)
    assert r.json()["changes_remaining"] == 0
    for client, h in ((owner_b, owner_h), (app, admin_h)):  # the window is used up for both
        r = client.put(f"{S}/{sid}/name", json={"name": "One Too Many"}, headers=h)
        assert r.status_code == 429, r.text
    assert _name(sid) == "By Admin 2"
    assert [a[3] for a in _audit(sid)] == ["admin", "owner", "admin"]


def test_a_linked_account_and_a_stranger_are_refused(app):
    sid = make_streamer("authtest-name4", user_id=make_user("name4-owner" + DOMAIN))
    make_user("name4-linked" + DOMAIN, streamer_id=sid)
    make_user("name4-stranger" + DOMAIN)
    for who, error in (("linked", "Only the creator's owner or an admin can change the display name"),
                       ("stranger", "Forbidden")):
        b = new_browser(app)
        resp = login(b, f"name4-{who}" + DOMAIN)
        r = b.put(f"{S}/{sid}/name", json={"name": "Hijacked"}, headers=csrf_headers(resp))
        assert r.status_code == 403 and r.json()["error"] == error, (who, r.text)
        if who == "linked":  # T19-2: the exception to L7 is this route only; the linked account still has the dashboard
            assert b.get(f"{S}/{sid}/settings").status_code == 200
    assert _name(sid) == "Auth Test" and _audit(sid) == []


def test_csrf_and_sign_in_are_required(app):
    sid, h = owned_creator(app, "authtest-name5", email="name5-owner" + DOMAIN)
    assert app.put(f"{S}/{sid}/name", json={"name": "No Csrf"}).status_code == 403
    assert new_browser(app).put(f"{S}/{sid}/name", json={"name": "Anon"}, headers=h).status_code in (401, 403)
    assert _name(sid) == "Auth Test"


@pytest.mark.parametrize("body", [
    {"name": ""}, {"name": "   "}, {"name": "x" * 101}, {"name": 5}, {"name": None}, {},
    {"name": "Ok", "slug": "other"},                       # unknown field: the slug is never changeable here
    {"name": "Zero\u200bWidth"}, {"name": "Bidi\u202eflip"}, {"name": "Ctrl\x07"}, {"name": "Private\ue000"},
])
def test_invalid_names_are_422_and_change_nothing(app, body):
    slug = f"authtest-name6-{abs(hash(repr(body))) % 10**6}"
    sid, h = owned_creator(app, slug, email=f"{slug}-owner" + DOMAIN)
    r = app.put(f"{S}/{sid}/name", json=body, headers=h)
    assert r.status_code == 422, r.text
    assert _name(sid) == "Auth Test" and _audit(sid) == []


def test_a_100_character_name_and_non_latin_names_are_accepted(app):
    sid, h = owned_creator(app, "authtest-name7", email="name7-owner" + DOMAIN)
    assert app.put(f"{S}/{sid}/name", json={"name": "y" * 100}, headers=h).status_code == 200
    r = app.put(f"{S}/{sid}/name", json={"name": "अंकित गेमिंग"}, headers=h)
    assert r.status_code == 200 and _name(sid) == "अंकित गेमिंग", r.text
    # checkout mode: no edit-distance rule, so ordinary names the audio-time filter refuses are fine
    r = app.put(f"{S}/{sid}/name", json={"name": "Never Racing"}, headers=h)
    assert r.status_code == 200 and _name(sid) == "Never Racing", r.text


def test_a_blocked_name_is_refused_and_never_stored(app, caplog):
    """A term the engine blocks (from its audited corpus, as test_moderation_hardened), alone and inside a name."""
    term = next(t["term"] for t in mod._DATA["TERMS"] if mod.RANK[t["severity"]] >= mod.BLOCK_AT
                and " " not in t["term"].strip())
    sid, h = owned_creator(app, "authtest-name8", email="name8-owner" + DOMAIN)
    for name in (term, f"{term} gaming"):
        r = app.put(f"{S}/{sid}/name", json={"name": name}, headers=h)
        assert r.status_code == 400 and r.json()["error"] == "This display name is not allowed", r.text
    assert _name(sid) == "Auth Test" and _audit(sid) == []
    assert term not in caplog.text


def test_concurrent_renames_never_exceed_the_limit(app):
    """The row lock serializes the count: 6 concurrent renames apply exactly 3."""
    owner = make_user("name9-owner" + DOMAIN)
    sid = make_streamer("authtest-name9", user_id=owner)

    async def run():
        repo = DashboardRepository(connection_factory(Settings()))
        return await asyncio.gather(*(repo.change_name(sid, f"Race {i}", actor_user_id=owner, via="owner",
                                                       max_changes=3, window_days=30) for i in range(6)))
    results = asyncio.run(run())
    assert sorted(r[0] for r in results) == ["applied"] * 3 + ["limited"] * 3
    assert len(_audit(sid)) == 3


def test_runtime_roles_cannot_rewrite_the_audit(app):
    sid, h = owned_creator(app, "authtest-name10", email="name10-owner" + DOMAIN)
    assert app.put(f"{S}/{sid}/name", json={"name": "Audited"}, headers=h).status_code == 200
    with db() as conn:  # the API's role
        for sql in ("UPDATE public.streamer_name_changes SET new_name = 'x'",
                    "DELETE FROM public.streamer_name_changes", "TRUNCATE public.streamer_name_changes"):
            with pytest.raises(Exception, match="permission denied"):
                with conn.transaction():
                    conn.execute(sql)
