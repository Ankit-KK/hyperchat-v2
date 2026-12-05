#!/usr/bin/env python3
"""Verify that the private R2 media bucket refuses every anonymous request (docs/media-access.md).

    python deploy/tools/check_media_access.py [--base URL ...] [--s3 URL] --key KEY [--key KEY ...]   (one URL at least)

--base: every public address the bucket ever had (its r2.dev URL, any custom domain); --s3: the unsigned S3 path
https://<account>.r2.cloudflarestorage.com/<bucket>. Read-only (GET/HEAD, unsigned, redirects not followed).
Exit 0 all passed, 1 a check failed, 2 bad arguments. A refusal cannot be told apart from a missing object: pass only
keys of objects that really exist.
"""

import argparse
import http.client
import re
import sys
from urllib.parse import quote, urlsplit

_MEDIA = re.compile(
    r"(voice-messages|donation-media|tts-audio|soundboards|hypersounds|hypersound-thumbs|creator-assets|system)"
    r"(/[^/\x00-\x1f]+){1,3}")
REFUSED = {400, 401, 403, 404}


def variants(key):
    """(label, method, raw path below the base, extra headers) for one protected key."""
    path = quote(key, safe="/")
    stem, ext = path.rsplit(".", 1)
    yield "plain", "GET", path, {}
    yield "head", "HEAD", path, {}
    yield "range", "GET", path, {"Range": "bytes=0-0"}
    yield "encoded-slash", "GET", path.replace("/", "%2F"), {}
    yield "dotdot", "GET", "x/../" + path, {}
    yield "encoded-dotdot", "GET", "x/%2e%2e/" + path, {}
    yield "double-slash", "GET", "/" + path, {}
    yield "upper-ext", "GET", f"{stem}.{ext.upper()}", {}
    yield "query", "GET", path + "?x=1", {}


def fetch(base, method, path, headers):
    """The status for exactly this path (http.client does not normalise it), or the error's class name."""
    url = urlsplit(base)
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = cls(url.hostname, url.port, timeout=15)
    try:
        conn.request(method, f"{url.path.rstrip('/')}/{path}",
                     headers={"User-Agent": "media-access-check", **headers})
        return conn.getresponse().status
    except (OSError, http.client.HTTPException) as exc:
        return type(exc).__name__
    finally:
        conn.close()


def valid_url(value):
    try:
        url = urlsplit(value)
        url.port  # raises ValueError on a bad port
    except ValueError:
        return False
    return (bool(url.hostname) and "@" not in url.netloc and not re.search(r"[^!-~]|[?#]", value)
            and (url.scheme == "https" or (url.scheme == "http" and url.hostname == "127.0.0.1")))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    # Checked before argparse, whose errors echo values: a pasted signed URL must never be printed.
    if any("x-amz-" in a.lower() or "?" in a for a in argv):
        print("error: inputs must not contain X-Amz- or a query string", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    parser.add_argument("--base", action="append", default=[])
    parser.add_argument("--s3")
    parser.add_argument("--key", action="append", required=True)
    args = parser.parse_args(argv)
    targets = args.base + ([args.s3] if args.s3 else [])
    for ok, message in (
            (bool(targets), "give --base and/or --s3"),
            (all(map(valid_url, targets)), "--base/--s3 must be https URLs (http only on 127.0.0.1), no userinfo"),
            (all(map(_MEDIA.fullmatch, args.key)), "a --key is not a media object key")):
        if not ok:
            print(f"error: {message}", file=sys.stderr)
            return 2

    results = []

    def check(base, key, label, method, path, headers, expected):
        status = fetch(base, method, path, headers)
        passed = status in expected
        results.append(passed)
        proof = "" if passed or status in (200, 206) else " (not proven)"
        print(f"{'PASS' if passed else 'FAIL'} {status} {method} {base} {key} [{label}]{proof}".encode(
            "ascii", "backslashreplace").decode())

    for base in targets:
        for key in args.key:
            for label, method, path, headers in variants(key):
                check(base, key, label, method, path, headers, REFUSED)

    if not args.s3:
        print("NOTE: no --s3 given, the S3 endpoint was not checked")
    failed = results.count(False)
    print(f"SUMMARY: {len(results)} checks, {failed} failed: {'FAIL' if failed else 'PASS'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
