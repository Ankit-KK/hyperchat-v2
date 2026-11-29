"""A request-body cap enforced before any route reads or parses the body (security audit run-6, NV6-3).

FastAPI reads a Pydantic body route's whole body and decodes it before the handler, its rate limits or its origin
check run, so without this the only bound was nginx's 12 MB. This middleware reads the body first, counting the bytes
actually streamed (a chunked body has no Content-Length), refuses with 413 past the cap without calling the route,
and hands the route the bytes it read. A declared Content-Length over the cap is refused before anything is read.

MAX_BODY: the largest legitimate JSON body is the soundboard PATCH (100 entries in each of its four lists, names of 60
characters): about 61 KiB even with every name in 4-byte characters and every id at its 64-character limit, and the
anonymous auth and signup bodies are under 8 KiB. 128 KiB leaves twice that. Routes that read their own raw body keep
their own limits: the donor and creator uploads (per-request limits up to nginx's cap) are not capped here, and the
two webhooks whose senders' bodies can exceed MAX_BODY get their own cap (each route also checks its own).
"""

import re

MAX_BODY = 128 * 1024
OWN_LIMITS: tuple[tuple[re.Pattern, int | None], ...] = (
    (re.compile(r"/api/v1/public/streamers/[^/]+/uploads/(?:voice|media)"), None),  # uploads.py: per-ticket limit
    (re.compile(r"/api/v1/streamers/[^/]+/images/(?:profile|background)"), None),  # creator_images.py: per kind
    (re.compile(r"/api/v1/webhooks/didit"), 512 * 1024),     # routers/kyc.py WEBHOOK_MAX_BYTES
    (re.compile(r"/api/v1/webhooks/telegram"), 256 * 1024),  # app.bots.telegram.MAX_BODY
)
TOO_LARGE = b'{"error":"Request body too large"}'


def limit_for(path: str) -> int | None:
    for pattern, limit in OWN_LIMITS:
        if pattern.fullmatch(path):
            return limit
    return MAX_BODY


class BodyLimit:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        limit = limit_for(scope.get("path", "")) if scope["type"] == "http" else None
        if limit is None:
            return await self.app(scope, receive, send)
        declared = [v for n, v in scope.get("headers") or () if n == b"content-length"]
        if declared and (not declared[-1].isdigit() or int(declared[-1]) > limit):
            return await _refuse(send)
        body, message = bytearray(), {"more_body": True}
        while message.get("more_body"):
            message = await receive()
            if message["type"] != "http.request":  # the client went away: let the route see it
                return await self.app(scope, _replay([message], receive), send)
            body += message.get("body", b"")
            if len(body) > limit:
                return await _refuse(send)
        await self.app(scope, _replay([{"type": "http.request", "body": bytes(body), "more_body": False}], receive),
                       send)


def _replay(messages: list[dict], receive):
    async def replayed():
        return messages.pop(0) if messages else await receive()
    return replayed


async def _refuse(send) -> None:
    await send({"type": "http.response.start", "status": 413,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(TOO_LARGE)).encode()),
                            (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": TOO_LARGE})
