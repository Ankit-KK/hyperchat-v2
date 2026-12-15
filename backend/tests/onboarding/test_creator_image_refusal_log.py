"""A refused creator image upload is logged with its fixed reason code (SECURITY-REMEDIATION-PLANS-20261213 item 6).
The real route function, service and validation, with the database, store and limiter replaced: no PostgreSQL."""

import io
import logging
import tracemalloc
import uuid
from collections import Counter
from types import SimpleNamespace

import pytest
from PIL import Image
from starlette.requests import Request

from app.core.errors import ApiError
from app.onboarding.images import MB, RATE_BUCKET, CreatorImageService, process
from app.routers.creator_images import upload_background, upload_profile
from app.security import refusals
from app.security.refusals import CREATORS, WINDOW_SECONDS, creator_image_refusal

pytestmark = pytest.mark.anyio
SID = "00000000-0000-4000-8000-000000000001"
ACCESS = SimpleNamespace(streamer=SimpleNamespace(id=SID), current=SimpleNamespace(user=SimpleNamespace(id="u")))

QUOTA = (f"creator:{SID}", RATE_BUCKET)


def png(size) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size).save(out, "PNG")
    return out.getvalue()


class Limiter:
    """AuthRepository.hit_rate_limit in memory, one window."""

    def __init__(self):
        self.hits = Counter()

    async def hit_rate_limit(self, key, bucket, limit, window_seconds):
        self.hits[key, bucket] += 1
        return self.hits[key, bucket] <= limit


def no_database():
    raise AssertionError("a refusal must not open a database connection")


class Service(CreatorImageService):
    """CreatorImageService without its I/O: the real validation, limits and logging, then a result."""
    error = None

    def __init__(self):
        super().__init__(no_database, object(), Limiter(), None)

    async def check_rate(self, streamer_id):
        if self.error:
            raise self.error
        await super().check_rate(streamer_id)

    async def upload(self, streamer_id, kind, data, content_type, crop, user_id):
        process(kind, data, content_type, crop)
        return {"ok": True}


def request(service, data: bytes, ctype="image/png", length=None) -> Request:
    async def receive():
        return {"type": "http.request", "body": data, "more_body": False}

    headers = [(b"content-type", ctype.encode())] + ([(b"content-length", length.encode())] if length else [])
    app = SimpleNamespace(state=SimpleNamespace(creator_images=service))
    return Request({"type": "http", "method": "PUT", "path": "/", "headers": headers, "query_string": b"",
                    "app": app}, receive)


def events(caplog):
    return [(r.reason, getattr(r, "streamer_id", None)) for r in caplog.records if getattr(r, "security_event", "") ==
            "creator_image_rejected"]


@pytest.mark.parametrize(("route", "kwargs", "status", "reason"), [
    (upload_profile, {"data": png((8, 8)), "ctype": "image/jpeg"}, 415, "image_signature_mismatch"),
    (upload_profile, {"data": b"GIF89a", "ctype": "image/gif"}, 415, "image_type_rejected"),
    (upload_profile, {"data": b""}, 400, "empty_body"),
    (upload_profile, {"data": b"x", "length": "12x"}, 400, "bad_content_length"),
    (upload_profile, {"data": b"x", "length": str(5 * MB + 1)}, 413, "image_too_large"),
    (upload_profile, {"data": b"x" * (5 * MB + 1)}, 413, "image_too_large"),
    (upload_profile, {"data": png((8, 8))[:40]}, 422, "image_corrupt"),
    (upload_background, {"data": png((640, 360))}, 422, "background_too_small"),
])
async def test_a_refused_image_is_logged_once_with_its_reason_code(caplog, route, kwargs, status, reason):
    crop = {} if route is upload_profile else dict.fromkeys(("crop_x", "crop_y", "crop_width", "crop_height"))
    service = Service()
    with pytest.raises(ApiError) as exc:
        await route(request(service, **kwargs), access=ACCESS, **crop)
    assert (exc.value.status, exc.value.reason) == (status, reason)  # the answer itself is unchanged
    assert events(caplog) == [(reason, SID)]
    assert service.limiter.hits.keys() <= {QUOTA}  # logging asks the database nothing


@pytest.mark.parametrize(("status", "reason"), [(429, "image_rate_limited"), (503, "uploads_not_configured")])
async def test_other_refusals_add_no_event_here(caplog, status, reason):
    service = Service()
    service.error = ApiError(status, "x", reason)
    with pytest.raises(ApiError):
        await upload_profile(request(service, png((8, 8))), access=ACCESS)
    assert events(caplog) == []  # 429 is logged by check_rate itself


def counts(caplog):
    return [(r.reason, r.count) for r in caplog.records
            if getattr(r, "security_event", "") == "creator_image_rejected" and hasattr(r, "count")]


async def refuse(service, times, answer, upload=upload_profile, kwargs=None, **body):
    for _ in range(times):  # every answer stays the same, logged or not
        with pytest.raises(ApiError) as exc:
            await upload(request(service, **body), access=ACCESS, **(kwargs or {}))
        assert (exc.value.status, exc.value.reason) == answer


BAD_CROP = {"crop_x": 1, "crop_y": None, "crop_width": None, "crop_height": None}


@pytest.mark.parametrize(("upload", "body", "kwargs", "answer", "logged", "attempts"), [
    (upload_profile, {"data": b"GIF89a", "ctype": "image/gif"}, {}, (415, "image_type_rejected"),
     "image_type_rejected", 0),
    (upload_profile, {"data": b"x", "length": "12x"}, {}, (400, "bad_content_length"), "bad_content_length", 0),
    (upload_profile, {"data": b"x", "length": str(5 * MB + 1)}, {}, (413, "image_too_large"), "image_too_large", 0),
    (upload_background, {"data": b"x"}, BAD_CROP, (400, "bad_crop"), "bad_crop", 0),
    (upload_profile, {"data": png((8, 8))[:40]}, {}, (422, "image_corrupt"), "image_corrupt", 20),
    (upload_profile, {"data": png((8, 8))}, {}, (429, "image_rate_limited"), "rate_limited", 70),
])
async def test_endless_refusals_log_a_bounded_number_of_lines(caplog, upload, body, kwargs, answer, logged, attempts):
    """The only limiter calls are main's: the upload quota, for the refusals that come after it."""
    service = Service()
    if logged == "rate_limited":
        for _ in range(20):
            await upload_profile(request(service, png((8, 8))), access=ACCESS)
    times = 20 if attempts == 20 else 50
    await refuse(service, times, answer, upload, kwargs, **body)
    assert events(caplog)[:5] == [(logged, SID)] * 5
    assert events(caplog)[5:] == [(logged, None)] * 2 and counts(caplog) == [(logged, 1), (logged, 10)]
    assert service.limiter.hits == (Counter({QUOTA: attempts}) if attempts else Counter())


async def test_one_reason_or_creator_does_not_hide_another(caplog):
    other = "00000000-0000-4000-8000-000000000002"
    for _ in range(5000):
        creator_image_refusal("image_type_rejected", SID)
    caplog.clear()
    creator_image_refusal("rate_limited", SID)
    creator_image_refusal("image_type_rejected", other)
    assert events(caplog) == [("rate_limited", SID), ("image_type_rejected", other)]


REASONS = ("bad_content_length", "bad_crop", "background_too_small", "empty_body", "image_corrupt",
           "image_signature_mismatch", "image_too_large", "image_type_rejected", "rate_limited")


def test_many_creators_use_a_fixed_amount_of_memory(caplog):
    """50,000 creators refused for every reason: the memory is that of the first 1,000 per reason, and no more."""
    caplog.set_level(logging.CRITICAL)  # the log lines themselves are not what is measured
    ids = [str(uuid.UUID(int=n)) for n in range(50_000)]
    tracemalloc.start()
    for sid in ids[:CREATORS]:
        for reason in REASONS:
            creator_image_refusal(reason, sid)
    full = tracemalloc.get_traced_memory()[0]
    for sid in ids[CREATORS:]:
        for reason in REASONS:
            creator_image_refusal(reason, sid)
    grown = tracemalloc.get_traced_memory()[0] - full
    tracemalloc.stop()
    assert full < 2_000_000 and grown < 50_000
    assert [len(h.logged) for h in refusals._hours.values()] == [CREATORS] * len(REASONS)
    assert [h.suppressed for h in refusals._hours.values()] == [len(ids) - CREATORS] * len(REASONS)


def test_only_creators_first_refused_after_the_maximum_lose_their_own_lines(caplog, monkeypatch):
    """Per reason and hour, the first 1,000 creators keep their 5 lines, however late they use them. A later creator is
    in the count only, for that reason only, and has its own lines again in the next hour."""
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(refusals, "time", SimpleNamespace(monotonic=lambda: clock.now))
    for n in range(CREATORS):
        creator_image_refusal("image_type_rejected", str(n))
    caplog.clear()
    for _ in range(50):
        creator_image_refusal("image_type_rejected", "late")
        creator_image_refusal("image_type_rejected", "0")
    assert events(caplog).count(("image_type_rejected", "0")) == 4  # with the first one above: 5
    assert ("image_type_rejected", "late") not in events(caplog)
    assert counts(caplog) == [("image_type_rejected", 1), ("image_type_rejected", 10)]
    creator_image_refusal("bad_crop", "late")
    clock.now += WINDOW_SECONDS
    creator_image_refusal("image_type_rejected", "late")
    assert events(caplog)[-3:] == [("bad_crop", "late"), ("image_type_rejected", None), ("image_type_rejected", "late")]
    assert counts(caplog)[-1] == ("image_type_rejected", 96)  # the exact total: nothing is lost without a trace


async def test_an_incomplete_crop_is_still_the_answer_when_uploads_are_not_configured(caplog):
    await refuse(None, 1, (400, "bad_crop"), upload_background, BAD_CROP, data=b"x")
    assert events(caplog) == [("bad_crop", SID)]


async def test_an_accepted_image_logs_no_refusal(caplog):
    caplog.set_level(logging.DEBUG)
    assert (await upload_profile(request(Service(), png((8, 8))), access=ACCESS)).status_code == 200
    assert events(caplog) == []
