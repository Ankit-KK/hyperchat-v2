"""Nothing under /api/ is ever stored by a browser, a proxy or Cloudflare unless its route says so itself (gate P-5).

A response without its own Cache-Control gets `no-store`: sign-in, administration, agency, invoices and every new route,
errors included. Only the public read routes are left alone: they set their own short max-age, and their errors none.
A 429 is `no-store` on every path, whatever its route says: a stored one would refuse callers who are not over a limit.
"""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

PUBLIC = ("/api/v1/public/", "/api/v1/metrics/")


def is_private_path(path: str) -> bool:
    return path.startswith("/api/") and not path.startswith(PUBLIC)


class NoStore:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        private = is_private_path(scope["path"])

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                if message["status"] == 429:
                    headers["Cache-Control"] = "no-store"
                elif private:
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, send_no_store)
