"""The /health checks of api-socket-install.sh (security audit run-6, NV6-1). Run as root with python3 -I -B, so
nothing is imported from the operator's current directory.

  local BODY ENV RELEASE   curl --unix-socket, no header: the deploy details of the release that should be running
  public BODY              through nginx (--resolve SITE:443:127.0.0.1): exactly the public answer. Nginx appends
                           127.0.0.1 for that connection; a request nginx forwarded is never local, so the API must
                           not show it the details
  ready BODY               no header, any release: the API is up and its database answers (restore-services.sh)

Exit 0 when the body passes, 1 otherwise (also for a body that is not a JSON object).
"""

import json
import sys

PUBLIC = {"status": "ok", "database": {"status": "ok"}}


def passes(kind: str, body: dict, *want: str) -> bool:
    if kind == "local":
        return body.get("status") == "ok" and [body.get("environment"), body.get("release")] == list(want)
    if kind == "public":
        return body == PUBLIC
    if kind == "ready":
        database = body.get("database")
        return body.get("status") == "ok" and isinstance(database, dict) and database.get("status") == "ok"
    raise ValueError(kind)


def main(argv: list[str]) -> int:
    kind, raw, *want = argv
    try:
        body = json.loads(raw)
    except ValueError:
        return 1
    return 0 if isinstance(body, dict) and passes(kind, body, *want) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
