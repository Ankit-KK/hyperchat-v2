"""Agency invoice PDF scanner (owner decision D2, 2026-12-05; migration 0077; docs/agency-invoice-scan.md).

python -m app.agency.invoice_scan: one pass per start (deploy/systemd/hyperchat-invscan.timer, every 5 minutes), under
its own OS user and the role hyperchat_invoice_scan (EXECUTE on agency_invoice_scan_next and _result only). For each
claimed invoice, one file at a time:

1. read the quarantined upload from the PRIVATE invoice store (size-capped) and require its SHA-256 to equal the
   invoice's (the PUT URL lives 5 minutes: a later overwrite is rejected as document_changed);
2. in-app pre-checks, no parser: size, `%PDF-` at byte 0, `%%EOF` in the last KiB;
3. ClamAV signatures present and built within 24 h (else the attempt is retried: nothing was scanned);
4. the structure step (pikepdf + qpdf) and the malware step (clamscan), each through the root launcher
   (sudo -n /usr/local/libexec/hyperchat-invoice-scan-step) in a transient sandboxed unit;
5. on PASS, the exact scanned bytes are stored at the clean key FIRST, then the result is recorded; the database checks
   the evidence again and only then moves the document to 'clean'. A failure in between leaves an unserved copy.

Outcomes. RETRY (the document stays quarantined; the database caps attempts): anything that fails BEFORE a step runs
(store or database down, stale or missing signatures, the launcher refused or never started a unit: no "Finished with
result" line, or systemd's own setup codes 200-243). REJECT (final): the document fails a pre-check or changed, or a
started step does anything but pass: a reject verdict, malware found, a timeout, an OOM kill, a crash, a non-zero exit
or unparseable output. Logs carry reason codes and ids only, never document content.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.storage.r2 import StorageError

log = logging.getLogger("hyperchat.invoice_scan")

ROLE = "hyperchat_invoice_scan"
MAX_BYTES = 5 * 1024 * 1024  # 0074's document_size cap (D2 allows up to 10 MB; the stricter one applies)
EOF_WINDOW = 1024
LAUNCHER = "/usr/local/libexec/hyperchat-invoice-scan-step"
CLAMAV_DB = Path("/var/lib/clamav")
SIGNATURE_MAX_AGE = timedelta(hours=24)  # the database enforces the same bound
STEP_TIMEOUT = 600  # seconds for one launcher call (the units have their own caps: 90 s and 180 s)
MAX_PER_RUN = 20
_FINISHED = re.compile(r"^Finished with result: ([a-z-]+)\s*$", re.M)
_EXITED = re.compile(r"code=exited/status=(\d+)")
_VDB = re.compile(r"^ClamAV-VDB:(\d{2} [A-Z][a-z]{2} \d{4} \d{2}-\d{2} [+-]\d{4}):(\d+):")
_SIGNATURE_NAME = re.compile(r"[^A-Za-z0-9._-]")


class Retry(Exception):
    """Nothing about the document was decided: the attempt is recorded and retried later."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Reject(Exception):
    """The document is rejected (final)."""

    def __init__(self, reason: str, evidence: dict | None = None) -> None:
        super().__init__(reason)
        self.reason, self.evidence = reason, evidence or {}


def precheck(data: bytes) -> None:
    """D2 step 1 (no parser)."""
    if not data:
        raise Reject("precheck_empty")
    if len(data) > MAX_BYTES:
        raise Reject("precheck_too_large")
    if not data.startswith(b"%PDF-"):
        raise Reject("precheck_not_pdf")
    if b"%%EOF" not in data[-EOF_WINDOW:]:
        raise Reject("precheck_no_eof")


def signatures(db: Path = CLAMAV_DB, now: datetime | None = None) -> dict:
    """The daily signature database's build time and version from its CVD/CLD header; Retry when missing or older than
    SIGNATURE_MAX_AGE (freshclam does not touch its own state file on a run with nothing new, so the publisher's build
    time is the freshness evidence)."""
    now = now or datetime.now(timezone.utc)
    best = None
    for name in ("daily.cld", "daily.cvd"):
        try:
            with open(db / name, "rb") as fh:
                header = fh.read(512).split(b"\0", 1)[0].decode("ascii", "replace")
        except OSError:
            continue
        m = _VDB.match(header)
        if not m:
            continue
        built = datetime.strptime(m.group(1), "%d %b %Y %H-%M %z")
        if best is None or built > best[0]:
            best = (built, int(m.group(2)))
    if best is None:
        raise Retry("signatures_missing")
    if not timedelta(hours=-1) <= now - best[0] <= SIGNATURE_MAX_AGE:
        raise Retry("signatures_stale")
    return {"built_at": best[0].astimezone(timezone.utc).isoformat(), "version": best[1]}


@dataclass
class StepRun:
    rc: int
    stdout: str
    stderr: str


def _unit_result(step: str, run: StepRun) -> str:
    """How the transient unit ended, or Retry when it never ran (launcher or sudo refusal, systemd setup failure)."""
    m = _FINISHED.search(run.stderr)
    if m is None:
        raise Retry(f"{step}_not_started")
    exited = _EXITED.search(run.stderr)
    if m.group(1) == "exit-code" and exited and 200 <= int(exited.group(1)) <= 243:
        raise Retry(f"{step}_unit_setup_failed")
    return m.group(1)


def structure_verdict(run: StepRun) -> dict:
    result = _unit_result("structure", run)
    if result != "success" or run.rc != 0:
        raise Reject(f"structure_{result.replace('-', '_')}" if result != "success" else "structure_exit")
    lines = [line for line in run.stdout.splitlines() if line.strip()]
    try:
        verdict = json.loads(lines[-1]) if len(lines) == 1 else None
    except ValueError:
        verdict = None
    if not isinstance(verdict, dict) or verdict.get("verdict") not in ("pass", "reject") \
            or not isinstance(verdict.get("reason"), str):
        raise Reject("structure_unparseable")
    kept = {k: verdict[k] for k in ("verdict", "reason", "uri", "pages", "objects", "qpdf", "pikepdf") if k in verdict}
    if verdict["verdict"] != "pass":
        reason = re.sub(r"[^a-z0-9_:.-]", "_", verdict["reason"].lower())[:60] or "unknown"
        raise Reject(f"structure:{reason}", {"structure": kept})
    return kept


def malware_verdict(run: StepRun) -> dict:
    result = _unit_result("malware", run)
    lines = [line for line in run.stdout.splitlines() if line.strip()]
    if result == "success" and run.rc == 0 and lines == ["/scan/input.pdf: OK"]:
        return {"result": "clean"}
    if result == "exit-code" and run.rc == 1 and len(lines) == 1 and lines[0].endswith(" FOUND"):
        name = _SIGNATURE_NAME.sub("_", lines[0].removeprefix("/scan/input.pdf: ").removesuffix(" FOUND"))[:100]
        raise Reject("malware_found", {"malware": {"result": "found", "signature": name}})
    raise Reject(f"malware_{result.replace('-', '_')}" if result != "exit-code" else "malware_error")


async def run_step(step: str, document_id: str, data: bytes) -> StepRun:
    """The launcher through sudo, the document on its stdin (it never opens a path of ours); the caller classifies."""
    proc = await asyncio.create_subprocess_exec(
        "sudo", "-n", LAUNCHER, step, document_id, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env={"PATH": "/usr/bin:/bin"})
    try:
        out, err = await asyncio.wait_for(proc.communicate(data), STEP_TIMEOUT)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise Retry(f"{step}_launcher_timeout") from None
    # stderr keeps its TAIL: systemd-run's "Finished with result" line comes last, after anything the step printed
    return StepRun(proc.returncode, out.decode("utf-8", "replace")[:4096], err.decode("utf-8", "replace")[-4096:])


@dataclass
class Claim:
    scan_id: int
    invoice_id: str
    agency_id: str
    document_id: str
    sha256: str
    size: int


@dataclass
class Scanner:
    connection_factory: object
    store: object
    launcher: object = run_step
    signature_db: Path = CLAMAV_DB
    clock: object = field(default=lambda: datetime.now(timezone.utc))

    async def _next(self) -> Claim | None:
        async with self.connection_factory() as conn, conn.cursor() as cur:
            await cur.execute("SELECT o_scan, o_invoice::text, o_agency::text, o_document::text, o_sha256, o_size "
                              "FROM public.agency_invoice_scan_next()")
            row = await cur.fetchone()
        return Claim(*row) if row else None

    async def _record(self, claim: Claim, outcome: str, reason: str | None, sha256: str | None,
                      evidence: dict | None) -> str:
        async with self.connection_factory() as conn, conn.cursor() as cur:
            await cur.execute("SELECT public.agency_invoice_scan_result(%s, %s, %s, %s, %s::jsonb)",
                              (claim.scan_id, outcome, reason, sha256,
                               json.dumps(evidence, sort_keys=True) if evidence is not None else None))
            return (await cur.fetchone())[0]

    async def _scan(self, claim: Claim) -> tuple[str, str | None, str | None, dict | None]:
        from app.routers.agency_invoices import clean_key, quarantine_key
        try:
            data = await self.store.read_invoice_upload(quarantine_key(claim.agency_id, claim.document_id),
                                                        max_bytes=MAX_BYTES)
        except StorageError as exc:
            if str(exc) == "too_large":
                raise Reject("precheck_too_large") from None
            if "NoSuchKey" in str(exc) or "404" in str(exc):  # nothing examined (a wrong bucket looks the same)
                raise Retry("document_missing") from None
            raise Retry("store_read_failed") from None
        sha256 = hashlib.sha256(data).hexdigest()
        if sha256 != claim.sha256:
            raise Reject("document_changed")
        precheck(data)
        sigs = signatures(self.signature_db, self.clock())
        structure = structure_verdict(await self.launcher("structure", claim.document_id, data))
        malware = malware_verdict(await self.launcher("malware", claim.document_id, data))
        evidence = {"precheck": "ok", "structure": structure, "malware": malware, "signatures": sigs,
                    "uri": bool(structure.get("uri")), "size": len(data)}
        try:
            await self.store.put_invoice_clean(clean_key(claim.agency_id, claim.document_id), data)
        except StorageError:
            raise Retry("store_write_failed") from None
        return "pass", None, sha256, evidence

    async def run_once(self, limit: int = MAX_PER_RUN) -> list[str]:
        """Claims nothing while the signatures are missing or stale: a host-wide fault must not use up the attempts
        (5 per invoice) of every document it would have claimed."""
        results = []
        try:
            signatures(self.signature_db, self.clock())
        except Retry as r:
            log.warning("invoice scan skipped", extra={"reason": r.reason})
            return results
        for _ in range(limit):
            claim = await self._next()
            if claim is None:
                break
            try:
                outcome, reason, sha256, evidence = await self._scan(claim)
            except Retry as r:
                outcome, reason, sha256, evidence = "retry", r.reason, None, None
            except Reject as r:
                outcome, reason, sha256, evidence = "reject", r.reason, None, r.evidence or None
            recorded = await self._record(claim, outcome, reason, sha256, evidence)
            log.info("invoice scan", extra={"scan": claim.scan_id, "outcome": outcome, "reason": reason,
                                            "recorded": recorded})
            results.append(recorded)
        return results


async def run_cli(settings) -> int:
    """One pass. Exit 0 done or disabled, 1 a recorded call failed, 2 refused to start."""
    if settings.db_user != ROLE:  # never the API's credential
        print(f"refused: HYPERCHAT_DB_USER must be {ROLE}", file=sys.stderr)
        return 2
    if not settings.invoice_scan_enabled:
        print("invoice scan: disabled (HYPERCHAT_INVOICE_SCAN_ENABLED is not true); documents stay quarantined")
        return 0
    from app.cli import connection_factory
    from app.storage.r2 import build_invoice_store
    store = build_invoice_store(settings)
    if store is None:
        print("invoice scan: the private invoice store is not configured; documents stay quarantined")
        return 0
    results = await Scanner(connection_factory(settings), store).run_once()
    print(f"invoice scan: {len(results)} attempt(s): {', '.join(results) or 'nothing to scan'}")
    return 0


def main() -> int:
    from app.core.config import get_settings
    from app.core.logging import configure_logging
    settings = get_settings()
    configure_logging(settings.log_level)
    return asyncio.run(run_cli(settings))


if __name__ == "__main__":
    raise SystemExit(main())
