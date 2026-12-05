"""D2 invoice scanner (0077) without a database or a server: pre-checks, signature freshness, how a launcher result is
classified (retry before a step runs, reject after), the write order (clean copy before the recorded pass) and the
bytes handed to the launcher. The migration's own checks are in test_invoice_scan_db.py."""

import asyncio
import hashlib
import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest

from app.agency import invoice_scan as scan
from app.routers.agency_invoices import clean_key, quarantine_key
from app.storage.memory import InMemoryObjectStore, StoredObject

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
PDF = b"%PDF-1.7\n" + b"1 0 obj\n<<>>\nendobj\n" * 4 + b"%%EOF\n"
OK_STRUCTURE = json.dumps({"verdict": "pass", "reason": "ok", "uri": True, "pages": 1, "objects": 4, "qpdf": "11",
                           "pikepdf": "8"})
DONE = "Running as unit: x.service\nFinished with result: {}\nMain processes terminated with: code=exited/status={}\n"


def cvd(path, built: datetime, version: int = 28202) -> None:
    header = f"ClamAV-VDB:{built.strftime('%d %b %Y %H-%M %z')}:{version}:2000000:90:sig:builder:1"
    path.write_bytes(header.encode().ljust(512, b"\0") + b"body")


def ok(stdout: str) -> scan.StepRun:
    return scan.StepRun(0, stdout + "\n", DONE.format("success", 0))


@pytest.mark.parametrize(("data", "reason"), [
    (b"", "precheck_empty"),
    (b"%PDF-" + b"0" * scan.MAX_BYTES, "precheck_too_large"),
    (b" %PDF-1.7\n%%EOF", "precheck_not_pdf"),
    (b"%PDF-1.7\n%%EOF" + b"0" * 2000, "precheck_no_eof"),
], ids=["empty", "too_large", "not_pdf", "no_eof"])
def test_precheck_rejects(data, reason):
    with pytest.raises(scan.Reject) as e:
        scan.precheck(data)
    assert e.value.reason == reason


def test_precheck_passes_a_plain_pdf():
    scan.precheck(PDF)


def test_signatures_take_the_newest_header_and_refuse_stale_or_missing(tmp_path):
    with pytest.raises(scan.Retry, match="signatures_missing"):
        scan.signatures(tmp_path, NOW)
    cvd(tmp_path / "daily.cvd", NOW - timedelta(hours=30), 1)
    with pytest.raises(scan.Retry, match="signatures_stale"):
        scan.signatures(tmp_path, NOW)
    cvd(tmp_path / "daily.cld", NOW - timedelta(hours=2), 2)
    assert scan.signatures(tmp_path, NOW) == {"built_at": "2026-12-05T10:00:00+00:00", "version": 2}
    cvd(tmp_path / "daily.cld", NOW + timedelta(hours=3), 3)  # a clock far ahead is not evidence either
    with pytest.raises(scan.Retry, match="signatures_stale"):
        scan.signatures(tmp_path, NOW)
    (tmp_path / "daily.cld").write_bytes(b"garbage")
    with pytest.raises(scan.Retry, match="signatures_stale"):  # the stale cvd is the only readable header
        scan.signatures(tmp_path, NOW)


def test_structure_verdicts():
    assert scan.structure_verdict(ok(OK_STRUCTURE))["uri"] is True
    with pytest.raises(scan.Reject) as e:
        scan.structure_verdict(ok(json.dumps({"verdict": "reject", "reason": "active_content:OpenAction"})))
    assert e.value.reason == "structure:active_content:openaction"
    assert e.value.evidence["structure"]["verdict"] == "reject"
    for run, reason in [
        (scan.StepRun(1, "", DONE.format("exit-code", 1)), "structure_exit_code"),
        (scan.StepRun(0, "", "Finished with result: timeout\n"), "structure_timeout"),
        (scan.StepRun(0, "", "Finished with result: oom-kill\n"), "structure_oom_kill"),
        (ok("not json"), "structure_unparseable"),
        (ok(OK_STRUCTURE + "\n" + OK_STRUCTURE), "structure_unparseable"),
        (ok(json.dumps({"verdict": "maybe", "reason": "x"})), "structure_unparseable"),
    ]:
        with pytest.raises(scan.Reject) as e:
            scan.structure_verdict(run)
        assert e.value.reason == reason


def test_a_step_that_never_ran_is_retried_not_rejected():
    for run, reason in [
        (scan.StepRun(1, "", "sudo: a password is required\n"), "structure_not_started"),
        (scan.StepRun(75, "", ""), "structure_not_started"),  # the launcher's own lock
        (scan.StepRun(226, "", DONE.format("exit-code", 226)), "structure_unit_setup_failed"),  # NAMESPACE
    ]:
        with pytest.raises(scan.Retry) as e:
            scan.structure_verdict(run)
        assert e.value.reason == reason


def test_malware_verdicts():
    assert scan.malware_verdict(ok("/scan/input.pdf: OK")) == {"result": "clean"}
    with pytest.raises(scan.Reject) as e:
        scan.malware_verdict(scan.StepRun(1, "/scan/input.pdf: Win.Test.EICAR_HDB-1 FOUND\n",
                                          DONE.format("exit-code", 1)))
    assert (e.value.reason, e.value.evidence) == ("malware_found",
                                                  {"malware": {"result": "found", "signature": "Win.Test.EICAR_HDB-1"}})
    for run, reason in [
        (scan.StepRun(2, "", DONE.format("exit-code", 2)), "malware_error"),
        (scan.StepRun(1, "something else\n", DONE.format("exit-code", 1)), "malware_error"),  # rc 1 without FOUND
        (ok("/scan/input.pdf: OK\nextra"), "malware_success"),
        (scan.StepRun(0, "", "Finished with result: timeout\n"), "malware_timeout"),
    ]:
        with pytest.raises(scan.Reject) as e:
            scan.malware_verdict(run)
        assert e.value.reason == reason


class FakeDb:
    """agency_invoice_scan_next / _result stand-ins: one claim, then nothing; records every result call."""

    def __init__(self, claim, order):
        self.claims, self.results, self.order = [claim], [], order

    def factory(self):
        db = self

        class Cursor:
            async def execute(self, sql, params=None):
                if "scan_next" in sql:
                    self.row = tuple(vars(db.claims.pop(0)).values()) if db.claims else None
                else:
                    db.order.append("record")
                    db.results.append(params)
                    self.row = ("clean" if params[1] == "pass" else params[1],)

            async def fetchone(self):
                return self.row

        class Conn:
            @asynccontextmanager
            async def _cur(self):
                yield Cursor()

            def cursor(self):
                return self._cur()

        @asynccontextmanager
        async def connect():
            yield Conn()
        return connect


class OrderedStore(InMemoryObjectStore):
    def __init__(self, order):
        super().__init__(private=True)
        self.order = order

    async def put_invoice_clean(self, key, data):
        self.order.append("clean_copy")
        await super().put_invoice_clean(key, data)


def setup(tmp_path, data=PDF, launcher=None):
    order = []
    agency, doc = str(uuid.uuid4()), str(uuid.uuid4())
    store = OrderedStore(order)
    store.objects[quarantine_key(agency, doc)] = StoredObject(data, "application/pdf", "", {})
    claim = scan.Claim(7, str(uuid.uuid4()), agency, doc, hashlib.sha256(PDF).hexdigest(), len(PDF))
    db = FakeDb(claim, order)
    (tmp_path / "clam").mkdir()
    cvd(tmp_path / "clam" / "daily.cld", NOW - timedelta(hours=1))
    seen = []

    async def default(step, data):
        seen.append((step, data))
        return ok(OK_STRUCTURE) if step == "structure" else ok("/scan/input.pdf: OK")
    scanner = scan.Scanner(db.factory(), store, launcher or default, tmp_path / "clam", lambda: NOW)
    return scanner, db, store, claim, order, seen


def test_a_pass_stores_the_clean_copy_before_recording(tmp_path):
    scanner, db, store, claim, order, seen = setup(tmp_path)
    assert asyncio.run(scanner.run_once()) == ["clean"]
    assert order == ["clean_copy", "record"]
    assert [s for s, _ in seen] == ["structure", "malware"] and all(d == PDF for _, d in seen)
    assert store.objects[clean_key(claim.agency_id, claim.document_id)].data == PDF
    scan_id, outcome, reason, sha, evidence = db.results[0]
    assert (scan_id, outcome, reason, sha) == (7, "pass", None, claim.sha256)
    evidence = json.loads(evidence)
    assert evidence["structure"]["verdict"] == "pass" and evidence["malware"] == {"result": "clean"}
    assert evidence["signatures"]["built_at"] == "2026-12-05T11:00:00+00:00" and evidence["uri"] is True


def test_a_changed_document_is_rejected_without_running_a_step(tmp_path):
    scanner, db, store, claim, order, seen = setup(tmp_path, data=PDF + b"x")
    assert asyncio.run(scanner.run_once()) == ["reject"]
    assert db.results[0][1:4] == ("reject", "document_changed", None) and seen == []


def test_stale_signatures_claim_nothing_a_missing_object_retries_and_a_rejecting_step_stores_nothing(tmp_path):
    scanner, db, store, claim, order, seen = setup(tmp_path)
    cvd(tmp_path / "clam" / "daily.cld", NOW - timedelta(days=2))
    assert asyncio.run(scanner.run_once()) == []
    assert db.claims == [claim] and db.results == [] and seen == []  # not claimed: no attempt used up

    (tmp_path / "m").mkdir()
    scanner, db, store, claim, order, seen = setup(tmp_path / "m")
    store.objects.clear()  # nothing was examined: a wrong bucket looks the same, so never a final reject
    asyncio.run(scanner.run_once())
    assert db.results[0][1:3] == ("retry", "document_missing") and seen == []

    async def found(step, data):
        if step == "structure":
            return ok(OK_STRUCTURE)
        return scan.StepRun(1, "/scan/input.pdf: Eicar-Signature FOUND\n", DONE.format("exit-code", 1))
    (tmp_path / "b").mkdir()
    scanner, db, store, claim, order, _ = setup(tmp_path / "b", launcher=found)
    asyncio.run(scanner.run_once())
    assert db.results[0][1:3] == ("reject", "malware_found")
    assert json.loads(db.results[0][4]) == {"malware": {"result": "found", "signature": "Eicar-Signature"}}
    assert clean_key(claim.agency_id, claim.document_id) not in store.objects


def test_a_store_failure_after_the_scan_is_a_retry_and_records_no_pass(tmp_path):
    scanner, db, store, claim, order, seen = setup(tmp_path)

    async def boom(key, data):
        raise scan.StorageError("r2_InternalError")
    store.put_invoice_clean = boom
    asyncio.run(scanner.run_once())
    assert db.results[0][1:3] == ("retry", "store_write_failed")


def test_run_cli_refuses_the_wrong_role_and_is_off_by_default():
    class S:
        db_user, invoice_scan_enabled = "hyperchat_app", True
    assert asyncio.run(scan.run_cli(S())) == 2
    S.db_user, S.invoice_scan_enabled = scan.ROLE, False
    assert asyncio.run(scan.run_cli(S())) == 0
