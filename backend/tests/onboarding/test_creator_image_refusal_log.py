"""A refused creator image upload is logged with its fixed reason code (SECURITY-REMEDIATION-PLANS-20261213 item 6).
The real route function and validation, with the database, store and limiter replaced: no PostgreSQL needed."""

import io
import logging
from types import SimpleNamespace

import pytest
from PIL import Image
from starlette.requests import Request

from app.core.errors import ApiError
from app.onboarding.images import MB, process
from app.routers.creator_images import upload_background, upload_profile

pytestmark = pytest.mark.anyio
SID = "00000000-0000-4000-8000-000000000001"
ACCESS = SimpleNamespace(streamer=SimpleNamespace(id=SID), current=SimpleNamespace(user=SimpleNamespace(id="u")))


def png(size) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size).save(out, "PNG")
    return out.getvalue()


class Service:
    """CreatorImageService without its I/O: the real validation, then a result."""
    error = None

    def ensure_available(self):
        pass

    async def check_rate(self, streamer_id):
        if self.error:
            raise self.error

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
    return [(r.reason, r.streamer_id) for r in caplog.records if getattr(r, "security_event", "") ==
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
    with pytest.raises(ApiError) as exc:
        await route(request(Service(), **kwargs), access=ACCESS, **crop)
    assert (exc.value.status, exc.value.reason) == (status, reason)  # the answer itself is unchanged
    assert events(caplog) == [(reason, SID)]


@pytest.mark.parametrize(("status", "reason"), [(429, "image_rate_limited"), (503, "uploads_not_configured")])
async def test_other_refusals_add_no_event_here(caplog, status, reason):
    service = Service()
    service.error = ApiError(status, "x", reason)
    with pytest.raises(ApiError):
        await upload_profile(request(service, png((8, 8))), access=ACCESS)
    assert events(caplog) == []  # 429 is logged by check_rate itself


async def test_an_accepted_image_logs_no_refusal(caplog):
    caplog.set_level(logging.DEBUG)
    assert (await upload_profile(request(Service(), png((8, 8))), access=ACCESS)).status_code == 200
    assert events(caplog) == []
