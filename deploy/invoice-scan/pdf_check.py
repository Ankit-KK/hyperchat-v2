#!/usr/bin/python3 -I
"""Structure and active-content check for ONE quarantined agency invoice PDF (owner decision D2, 2026-12-05).

Runs as step 2 of the pipeline in docs/agency-invoice-scan.md, inside a transient systemd unit (no network, read-only
system, memory and time caps, run by the unprivileged scanner user): `pdf_check.py <file>`. It never renders or
rasterises the document. Uses only Ubuntu packages: qpdf (Apache-2.0) and python3-pikepdf (MPL-2.0).

Prints exactly one JSON line and exits 0 when it reached a verdict:
  {"verdict": "pass" | "reject", "reason": <code>, "uri": bool, "pages": n, "objects": n, "qpdf": ver, "pikepdf": ver}
Any other outcome (a crash, a kill at the time or memory cap, a non-zero exit, unparseable output) is a reject for the
caller. Reason codes: qpdf_errors (exit 2), qpdf_warnings (exit 3: a damaged file qpdf had to repair), qpdf_failed,
encrypted, password, parse_error, too_many_pages, too_many_objects, no_pages, active_content:<key>.
"""

import json
import subprocess
import sys

MAX_PAGES = 100        # an invoice; a page bomb fails here or at the unit's time/memory cap
MAX_OBJECTS = 20_000
QPDF_TIMEOUT = 60
# Keys whose presence anywhere means active or embedded content: rejected (D2 step 2).
ACTIVE_KEYS = ("/JavaScript", "/JS", "/OpenAction", "/Launch", "/EmbeddedFile", "/EmbeddedFiles", "/AA", "/XFA",
               "/RichMedia", "/RichMediaExecute")
# Action types (/S) that run, submit, import or leave the document: rejected wherever they appear.
ACTIVE_ACTIONS = ("/JavaScript", "/Launch", "/SubmitForm", "/ImportData", "/GoToE", "/GoToR", "/Rendition", "/Sound",
                  "/Movie", "/RichMediaExecute", "/Hide", "/SetOCGState")
# Annotation subtypes (/Subtype values, not keys) that play media, embed 3D/files or host scripts: rejected.
ACTIVE_SUBTYPES = ("/RichMedia", "/Screen", "/Movie", "/Sound", "/3D", "/FileAttachment")


def verdict(result: str, reason: str, **extra) -> dict:
    return {"verdict": result, "reason": reason, **extra}


def qpdf_check(path: str) -> tuple[str | None, str]:
    """(reason, version): reason None when qpdf --check exits 0."""
    try:
        version = subprocess.run(["qpdf", "--version"], capture_output=True, text=True, timeout=10).stdout.split("\n")[0]
        done = subprocess.run(["qpdf", "--check", path], capture_output=True, timeout=QPDF_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return "qpdf_failed", ""
    reason = {0: None, 2: "qpdf_errors", 3: "qpdf_warnings"}.get(done.returncode, "qpdf_failed")
    return reason, version.removeprefix("qpdf version ").strip()


def _dicts(obj, pikepdf):
    """Every dictionary in one indirect object, including the DIRECT dictionaries and arrays nested in it (an action
    or a /Names tree is often direct); nested indirect objects are skipped here because pdf.objects lists them."""
    stack, seen = [obj], 0
    while stack:
        o = stack.pop()
        seen += 1
        if seen > MAX_OBJECTS:  # a deeply nested direct structure counts against the same cap
            raise OverflowError
        if isinstance(o, pikepdf.Stream):
            o = o.stream_dict
        if isinstance(o, pikepdf.Dictionary):
            yield o
            children = [o[k] for k in o.keys()]
        elif isinstance(o, pikepdf.Array):
            children = list(o)
        else:
            continue
        stack.extend(c for c in children if isinstance(c, (pikepdf.Dictionary, pikepdf.Array)) and not c.is_indirect)


def scan(pdf) -> tuple[str | None, bool, int]:
    """(active-content reason or None, a /URI seen, object count)."""
    import pikepdf
    uri = False
    objects = pdf.objects
    if len(objects) > MAX_OBJECTS:
        return "too_many_objects", uri, len(objects)
    try:
        for obj in objects:
            for d in _dicts(obj, pikepdf):
                keys = set(d.keys())
                for key in ACTIVE_KEYS + ("/EF",):  # /EF: a file specification that carries an embedded file
                    if key in keys:
                        return f"active_content:{key[1:]}", uri, len(objects)
                if str(d.get("/Type", "")) == "/EmbeddedFile":
                    return "active_content:EmbeddedFile", uri, len(objects)
                if "/Subtype" in keys and str(d.get("/Subtype")) in ACTIVE_SUBTYPES:
                    return f"active_content:{str(d.get('/Subtype'))[1:]}", uri, len(objects)
                if "/S" in keys and str(d.get("/S")) in ACTIVE_ACTIONS:
                    return f"active_content:{str(d.get('/S'))[1:]}", uri, len(objects)
                if "/URI" in keys:
                    uri = True  # flagged for the reviewer only (D2): an invoice may link to the issuer's website
    except OverflowError:
        return "too_many_objects", uri, len(objects)
    return None, uri, len(objects)


def check(path: str) -> dict:
    reason, qpdf_version = qpdf_check(path)
    if reason:
        return verdict("reject", reason, qpdf=qpdf_version)
    import pikepdf
    meta = {"qpdf": qpdf_version, "pikepdf": pikepdf.__version__}
    try:
        with pikepdf.open(path) as pdf:
            if pdf.is_encrypted:
                return verdict("reject", "encrypted", **meta)
            pages = len(pdf.pages)
            if pages == 0:
                return verdict("reject", "no_pages", pages=0, **meta)
            if pages > MAX_PAGES:
                return verdict("reject", "too_many_pages", pages=pages, **meta)
            active, uri, count = scan(pdf)
            if active:
                return verdict("reject", active, uri=uri, pages=pages, objects=count, **meta)
            return verdict("pass", "ok", uri=uri, pages=pages, objects=count, **meta)
    except pikepdf.PasswordError:
        return verdict("reject", "password", **meta)
    except Exception:  # noqa: BLE001 - any parser failure rejects; the type alone is not worth leaking
        return verdict("reject", "parse_error", **meta)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(64)
    print(json.dumps(check(sys.argv[1]), sort_keys=True))
