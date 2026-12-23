"""Creator image uploads (onboarding Stage 4) end to end on PostgreSQL: the real app, R2 replaced by the in-memory
store. Synthetic creators only (slugs authtest-...); rate-limit rows go with the env fixture's cleanup (upload:%)."""

import io
import itertools

import pytest
from PIL import Image

from app.onboarding.images import RATE_BUCKET
from app.routers.creator_images import service_for
from app.storage.memory import InMemoryObjectStore
from app.storage.r2 import StorageError
from tests.integration import (identifier,
    ORIGIN,
    csrf_headers,
    db,
    fixture_db,
    make_streamer,
    make_user,
    new_browser,
    owned_creator,
    requires_db,
    update_streamer,
)
from tests.onboarding.tiff import TIFF

pytestmark = requires_db
BASE = "https://media.example.test"
_n = itertools.count(1)


def png(size, color=(200, 30, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def imgs(app):
    store = InMemoryObjectStore(public_base=BASE)
    service_for(app.app).store = app.app_state.public.store = store
    app.store = store
    yield app


def put(client, ref, kind, data, headers, ctype="image/png", params=None):
    return client.put(f"/api/v1/streamers/{ref}/images/{kind}", content=data, params=params,
                      headers={**headers, "content-type": ctype})


def pointers(sid: str) -> tuple:
    with db() as conn:
        return conn.execute("SELECT brand_logo_url, background_url FROM public.streamers WHERE id = %s",
                            (sid,)).fetchone()


def creator(app) -> tuple[str, str, dict]:
    slug = f"authtest-img{next(_n)}"
    sid, h = owned_creator(app, slug, email=f"{slug}@authtest.invalid")
    return sid, slug, h


def other_user(app, **user) -> tuple:
    email = f"img-other{next(_n)}@authtest.invalid"
    make_user(email, **user)
    b = new_browser(app)
    r = b.post("/api/v1/auth/login", json={"email": email, "password": "Correct-Horse-9"}, headers=ORIGIN)
    assert r.status_code == 200, r.text
    return b, csrf_headers(r)


def test_owner_uploads_both_images_and_the_public_api_serves_them(imgs):
    sid, slug, h = creator(imgs)
    r = put(imgs, sid, "profile", png((1500, 1500)), h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert r.headers["cache-control"] == "no-store"
    assert [(v["width"], v["height"]) for v in body["variants"]] == [(1024, 1024), (256, 256)]
    assert body["quality_warning"] is False and body["url"] == body["variants"][0]["url"]
    logo = identifier(body["url"], BASE)  # responses carry signed URLs; the database keeps the identifier
    assert logo.startswith(f"{BASE}/creator-assets/{sid}/logo/") and logo.endswith(".webp")
    r = put(imgs, slug, "background", png((4000, 2000)), h)
    assert r.status_code == 200, r.text
    bg = r.json()
    assert [(v["width"], v["height"]) for v in bg["variants"]] == [(1920, 1080), (2560, 1440)]
    assert pointers(sid) == (logo, identifier(bg["url"], BASE))
    assert len(imgs.store.objects) == 4
    listed = imgs.get(f"/api/v1/streamers/{sid}/images")
    assert listed.status_code == 200
    view = listed.json()
    assert (view["profile"]["url"], view["background"]["url"]) == (body["url"], bg["url"])
    assert view["profile"]["validated"] and view["background"]["validated"]  # their ready records (0039)
    assert [v["url"] for v in view["background"]["variants"]] == [v["url"] for v in bg["variants"]]
    public = imgs.get(f"/api/v1/public/streamers/{slug}").json()
    assert (public["brand_logo_url"], public["background_url"]) == (body["url"], bg["url"])


def test_linked_account_may_upload(imgs):
    sid, _, _ = creator(imgs)
    b, h = other_user(imgs, streamer_id=sid)
    r = put(b, sid, "profile", png((300, 300)), h)
    assert r.status_code == 200, r.text
    assert r.json()["quality_warning"] is True
    assert pointers(sid)[0] == identifier(r.json()["url"], BASE)


def test_stranger_403_and_anonymous_401(imgs):
    sid, _, _ = creator(imgs)
    other_sid = make_streamer(f"authtest-imgx{next(_n)}")
    b, h = other_user(imgs, streamer_id=other_sid)
    assert put(b, sid, "profile", png((300, 300)), h).status_code == 403
    anon = new_browser(imgs)
    assert anon.put(f"/api/v1/streamers/{sid}/images/profile", content=png((300, 300)),
                    headers={**ORIGIN, "content-type": "image/png"}).status_code == 401
    assert anon.get(f"/api/v1/streamers/{sid}/images").status_code == 401
    assert pointers(sid) == (None, None) and imgs.store.objects == {}


def test_csrf_required(imgs):
    sid, _, h = creator(imgs)
    assert put(imgs, sid, "profile", png((300, 300)), {"origin": h["origin"]}).status_code == 403
    assert put(imgs, sid, "profile", png((300, 300)), {**h, "origin": "https://evil.example"}).status_code == 403
    assert pointers(sid) == (None, None)


def test_pending_creator_may_upload(imgs):
    sid, _, h = creator(imgs)
    update_streamer(sid, status="pending")
    r = put(imgs, sid, "background", png((1920, 1080)), h)
    assert r.status_code == 200, r.text
    assert pointers(sid)[1] == identifier(r.json()["url"], BASE)


def test_validation_failures_leave_nothing(imgs):
    sid, _, h = creator(imgs)
    assert put(imgs, sid, "background", png((1800, 1000)), h).status_code == 422
    assert put(imgs, sid, "profile", b"GIF89a" + b"\0" * 64, h, ctype="image/gif").status_code == 415
    assert put(imgs, sid, "profile", png((100, 100)), h, ctype="image/jpeg").status_code == 415
    assert put(imgs, sid, "background", png((4000, 2250)), h,
               params={"crop_x": 0, "crop_y": 0, "crop_width": 100}).status_code == 400
    assert pointers(sid) == (None, None) and imgs.store.objects == {}


@pytest.mark.parametrize("kind", ["profile", "background"])
@pytest.mark.parametrize("ctype", ["image/tiff", "image/png", "image/jpeg", "image/webp"])
def test_a_tiff_is_refused_under_its_own_or_another_name(imgs, kind, ctype):
    """GHSA-rr9w-vmjp-9cg9 needs a TIFF: none reaches the decoder, whatever it is called."""
    sid, _, h = creator(imgs)
    assert put(imgs, sid, kind, TIFF, h, ctype=ctype).status_code == 415
    assert imgs.store.objects == {} and pointers(sid) == (None, None)


def test_client_crop(imgs):
    sid, _, h = creator(imgs)
    r = put(imgs, sid, "background", png((4000, 2250)), h,
            params={"crop_x": 100, "crop_y": 50, "crop_width": 2560, "crop_height": 1440})
    assert r.status_code == 200, r.text
    assert [(v["width"], v["height"]) for v in r.json()["variants"]] == [(1920, 1080), (2560, 1440)]


def test_rate_limit_20_per_creator_per_day(imgs):
    sid, _, h = creator(imgs)
    with db() as conn:
        conn.execute("INSERT INTO public.rate_limits (ip_address, endpoint, request_count, window_start) "
                     "VALUES (%s, %s, 20, now())", (f"creator:{sid}", RATE_BUCKET))
    r = put(imgs, sid, "profile", png((300, 300)), h)
    assert r.status_code == 429 and r.json()["error"]
    assert pointers(sid) == (None, None)


def contents() -> dict[str, str]:
    """A digest of every table of the application, read as the owner, without `sessions`: its last-seen time is
    written by the sign-in check of every request, not by a refusal."""
    with fixture_db() as conn:
        tables = [t for (t,) in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' "
                                             "AND tablename <> 'sessions' ORDER BY 1").fetchall()]
        return {t: conn.execute(f'SELECT count(*) || coalesce(md5(string_agg(x::text, chr(10) ORDER BY x::text)), \'\') '
                                f'FROM public."{t}" AS x').fetchone()[0] for t in tables}


def test_logging_a_refusal_writes_nothing_to_the_database(imgs):
    sid, _, h = creator(imgs)
    before = contents()
    assert len(before) > 50
    for _ in range(30):  # refused before the upload quota: no table changes at all
        assert put(imgs, sid, "profile", b"GIF89a", h, ctype="image/gif").status_code == 415
        assert put(imgs, sid, "background", b"x", h, params={"crop_x": 1}).status_code == 400
    assert contents() == before
    with db() as conn:
        conn.execute("INSERT INTO public.rate_limits (ip_address, endpoint, request_count, window_start) "
                     "VALUES (%s, %s, 20, now())", (f"creator:{sid}", RATE_BUCKET))
    before = contents()
    for _ in range(30):
        assert put(imgs, sid, "profile", png((100, 100)), h).status_code == 429
    after = contents()
    assert {t for t in after if after[t] != before[t]} <= {"rate_limits"}
    with fixture_db() as conn:  # the quota row that main writes too, and no other
        assert conn.execute("SELECT endpoint, request_count FROM public.rate_limits WHERE ip_address = %s",
                            (f"creator:{sid}",)).fetchall() == [(RATE_BUCKET, 50)]


def test_failed_upload_keeps_the_pointer_and_deletes_its_objects(imgs):
    sid, _, h = creator(imgs)
    first = identifier(put(imgs, sid, "profile", png((900, 900)), h).json()["url"], BASE)
    live = set(imgs.store.objects)

    class FailSecondPut(InMemoryObjectStore):
        puts = 0

        async def put_object(self, key, data, **kw):
            FailSecondPut.puts += 1
            if FailSecondPut.puts == 2:
                raise StorageError("r2_InternalError")
            await super().put_object(key, data, **kw)

    failing = FailSecondPut(public_base=BASE)
    failing.objects = imgs.store.objects
    service_for(imgs.app).store = failing
    r = put(imgs, sid, "profile", png((900, 900), color=(1, 2, 3)), h)
    assert r.status_code == 502 and r.json()["error"]
    assert pointers(sid)[0] == first
    assert set(failing.objects) == live and len(failing.deleted) == 1


def test_replacement_swaps_the_pointer_and_keeps_the_old_objects(imgs):
    sid, slug, h = creator(imgs)
    first = identifier(put(imgs, sid, "profile", png((900, 900)), h).json()["url"], BASE)
    second = identifier(put(imgs, sid, "profile", png((900, 900), color=(0, 0, 255)), h).json()["url"], BASE)
    assert first != second and pointers(sid)[0] == second
    assert first[len(BASE) + 1:] in imgs.store.objects  # superseded objects stay (Phase B cleans them up)
    assert identifier(imgs.get(f"/api/v1/public/streamers/{slug}").json()["brand_logo_url"], BASE) == second


def test_same_image_again_reuses_its_objects(imgs):
    sid, _, h = creator(imgs)
    a = put(imgs, sid, "profile", png((900, 900)), h).json()
    b = put(imgs, sid, "profile", png((900, 900)), h).json()
    assert a["url"] == b["url"] and len(imgs.store.objects) == 2


def test_r2_not_configured_is_503(imgs):
    sid, _, h = creator(imgs)
    service_for(imgs.app).store = None
    assert put(imgs, sid, "profile", png((300, 300)), h).status_code == 503
