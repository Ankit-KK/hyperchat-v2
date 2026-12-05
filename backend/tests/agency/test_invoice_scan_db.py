"""Migration 0077 (owner decision D2): the invoice scan gate in the database. Only hyperchat_invoice_scan can claim and
record; a PASS moves the document to 'clean' only with matching SHA-256 and complete, fresh evidence; a reject is final;
a retry waits; scan records are append-only; nothing but a stored PASS lets an admin review the invoice. The end-to-end
test runs the real orchestrator (app.agency.invoice_scan.Scanner) against the database with a stand-in launcher."""

import asyncio
import json
import tempfile
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from app.agency import invoice_scan as scan
from app.routers.agency_invoices import clean_key
from tests.agency.test_agency_commission_rates_db import admin
from tests.agency.test_agency_invoicing_db import (ADMIN_INV, claim, eligible, partner, store,  # noqa: F401
                                                   submit, threshold, upload)
from tests.agency.test_agency_portal_db import AGENCY, portal  # noqa: F401
from tests.integration import PG_HOST, db, fixture_db, requires_db, target

pytestmark = requires_db
ROLE = "hyperchat_invoice_scan"


def agency(app, local: str) -> tuple:
    """An agency able to submit ten invoices of 1000: (its browser, headers)."""
    b, headers, agency_id, aff = partner(app, local)
    eligible(agency_id, aff, 10000)
    assert threshold(app, agency_id, 1000).status_code == 201
    return b, headers


def another(app, b, headers) -> tuple[str, str]:
    """A submitted invoice with a quarantined document: (invoice id, document sha256)."""
    doc = upload(app, b, headers)
    r = submit(b, headers, claim(doc, 1000, f"S-{uuid.uuid4().hex[:6]}"))
    assert r.status_code == 201, r.text
    return r.json()["id"], doc[1]


def submitted(app, local: str) -> tuple[str, str, object]:
    """One agency's submitted invoice: (invoice id, document sha256, the agency's browser)."""
    b, headers = agency(app, local)
    return (*another(app, b, headers), b)


def take(invoice: str) -> tuple:
    """Claim scans until this invoice's comes up; any other test's invoice claimed on the way is put back as a retry."""
    with db(ROLE) as conn:
        for _ in range(500):
            row = conn.execute("SELECT * FROM public.agency_invoice_scan_next()").fetchone()
            assert row is not None, f"{invoice} was never claimed"
            if str(row[1]) == invoice:
                return row
            assert result(row[0], "retry", "test_skip") == "retry"
    raise AssertionError("claim loop")


def result(scan_id: int, outcome: str, reason: str | None = None, sha: str | None = None, evidence=None) -> str:
    with db(ROLE) as conn:
        return conn.execute("SELECT public.agency_invoice_scan_result(%s, %s, %s, %s, %s::jsonb)",
                            (scan_id, outcome, reason, sha, json.dumps(evidence) if evidence is not None else None)
                            ).fetchone()[0]


def evidence(built: datetime | None = None, **over) -> dict:
    e = {"structure": {"verdict": "pass", "reason": "ok"}, "malware": {"result": "clean"},
         "signatures": {"built_at": (built or datetime.now(UTC) - timedelta(hours=1)).isoformat(), "version": 1}}
    return {**e, **over}


def doc_state(invoice: str) -> str:
    with db("hyperchat_readonly") as conn:
        return conn.execute("SELECT document_state FROM public.agency_invoices WHERE id = %s", (invoice,)).fetchone()[0]


def review(app, invoice: str):
    a, h = admin(app, f"scan-rev-{invoice[:8]}")
    return a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "review"}, headers=h)


def test_evidence_is_checked_by_the_database(portal, store):  # noqa: F811
    """Each refused PASS shape on its own invoice (the attempt cap is 5)."""
    cases = [
        ("0" * 64, evidence()),
        (None, evidence(structure={"verdict": "reject"})),
        (None, evidence(malware={"result": "found"})),
        (None, evidence(built=datetime.now(UTC) - timedelta(hours=25))),
        (None, evidence(built=datetime.now(UTC) + timedelta(hours=2))),
        (None, evidence(signatures={"built_at": "yesterday"})),
        (None, {"structure": {"verdict": "pass"}, "malware": {"result": "clean"}}),
    ]
    b, headers = agency(portal, "scan-ev")
    for i, (bad_sha, ev) in enumerate(cases):
        invoice, sha = another(portal, b, headers)
        row = take(invoice)
        assert result(row[0], "pass", None, bad_sha or sha, ev) == "evidence_refused", (i, ev)
        assert doc_state(invoice) == "quarantined"
        assert result(row[0], "pass", None, sha, evidence()) == "not_pending"  # recorded once
    assert result(-1, "retry", "x") == "not_found"
    assert result(row[0], "maybe", "x") == "bad_request"
    assert result(row[0], "reject", None) == "bad_request"  # a reason is required
    assert result(row[0], "retry", "Bad Reason!") == "bad_request"


def test_pass_then_review(portal, store):  # noqa: F811
    invoice, sha, b = submitted(portal, "scan-ok")
    row = take(invoice)
    assert str(row[1]) == invoice and row[4] == sha
    with db(ROLE) as conn:  # one pending claim per invoice: it is not handed out twice
        claimed = [str(r[1]) for r in conn.execute("SELECT * FROM public.agency_invoice_scan_next()").fetchall()]
    assert invoice not in claimed
    assert result(row[0], "pass", None, sha, evidence()) == "clean"
    assert doc_state(invoice) == "clean"
    assert review(portal, invoice).json()["state"] == "under_review"
    with fixture_db() as conn:  # the scan record is finished once, never changed or removed
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("UPDATE public.agency_invoice_document_scans SET outcome = 'reject', reason = 'x' "
                         "WHERE id = %s", (row[0],))
    with fixture_db() as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM public.agency_invoice_document_scans WHERE id = %s", (row[0],))


def test_a_reject_is_final_and_a_retry_waits(portal, store):  # noqa: F811
    invoice, sha, b = submitted(portal, "scan-rej")
    row = take(invoice)
    assert result(row[0], "retry", "signatures_stale") == "retry"
    with db(ROLE) as conn:  # retried 15 minutes later at the earliest
        seen = [str(r[1]) for r in iter(lambda: conn.execute("SELECT * FROM public.agency_invoice_scan_next()")
                                         .fetchone(), None)]
    assert invoice not in seen
    with fixture_db() as conn:  # TEST-ONLY: age the attempt
        conn.execute("ALTER TABLE public.agency_invoice_document_scans DISABLE TRIGGER agency_invoice_document_scans_guard")
        conn.execute("UPDATE public.agency_invoice_document_scans SET started_at = started_at - interval '1 hour' "
                     "WHERE invoice_id = %s", (invoice,))
        conn.execute("ALTER TABLE public.agency_invoice_document_scans ENABLE TRIGGER agency_invoice_document_scans_guard")
    row = take(invoice)
    assert result(row[0], "reject", "malware_found", None, {"malware": {"result": "found", "signature": "X"}}) \
        == "rejected"
    assert doc_state(invoice) == "rejected"
    with fixture_db() as conn:  # final: it never returns to quarantine or becomes clean
        for state in ("quarantined", "clean"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("UPDATE public.agency_invoices SET document_state = %s WHERE id = %s", (state, invoice))
    assert review(portal, invoice).json()["error"].startswith("The document has not passed validation")
    a, h = admin(portal, "scan-rej-root")  # the admin still rejects the invoice, releasing its reservation
    r = a.post(f"{ADMIN_INV}/{invoice}/decision", json={"action": "reject", "reason": "document failed the scan"},
               headers=h)
    assert r.json() == {"id": invoice, "state": "rejected"}


def test_only_the_scanner_role_reaches_the_gate():
    for role in ("hyperchat_app", "hyperchat_readonly", "hyperchat_worker", "hyperchat_rates"):
        with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT * FROM public.agency_invoice_scan_next()")
    with db(ROLE) as conn:
        for sql in ("SELECT 1 FROM public.agency_invoices LIMIT 1",
                    "SELECT 1 FROM public.agency_invoice_document_scans LIMIT 1"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
    with db("hyperchat_app") as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("INSERT INTO public.agency_invoice_document_scans (invoice_id, document_sha256) "
                     "VALUES (gen_random_uuid(), repeat('0', 64))")


def test_the_orchestrator_end_to_end(portal, store, monkeypatch):  # noqa: F811
    """The real Scanner on the database (as hyperchat_invoice_scan) and the private store, the launcher stood in."""
    import tests.agency.test_agency_invoicing_db as invoicing
    monkeypatch.setattr(invoicing, "PDF", b"%PDF-1.7\n" + b"0" * 200 + b"\n%%EOF\n")  # passes the pre-checks
    invoice, sha, b = submitted(portal, "scan-e2e")
    seen = []

    async def launcher(step, document_id, data):
        seen.append(step)
        if step == "structure":
            return scan.StepRun(0, json.dumps({"verdict": "pass", "reason": "ok", "uri": False}) + "\n",
                                "Finished with result: success\n")
        return scan.StepRun(0, "/scan/input.pdf: OK\n", "Finished with result: success\n")

    @asynccontextmanager
    async def connect():
        name, port = target()
        async with await psycopg.AsyncConnection.connect(f"host={PG_HOST} port={port} dbname={name} user={ROLE}",
                                                         autocommit=True) as conn:
            yield conn

    with tempfile.TemporaryDirectory() as clam:
        built = (datetime.now(UTC) - timedelta(hours=1)).strftime("%d %b %Y %H-%M +0000")
        (Path(clam) / "daily.cld").write_bytes(f"ClamAV-VDB:{built}:9:1:90:x:y:1".encode().ljust(512, b"\0"))
        scanner = scan.Scanner(connect, store, launcher, Path(clam))
        for _ in range(50):  # other tests' invoices may come first (their documents are not in this store)
            asyncio.run(scanner.run_once(limit=5))
            if doc_state(invoice) != "quarantined":
                break
    assert doc_state(invoice) == "clean" and seen[-2:] == ["structure", "malware"]
    with db("hyperchat_readonly") as conn:
        agency, document = conn.execute("SELECT agency_id::text, document_id::text FROM public.agency_invoices "
                                        "WHERE id = %s", (invoice,)).fetchone()
    assert store.objects[clean_key(agency, document)].cache_control == "private, no-store"
    link = b.get(f"/api/v1/agency/invoices/{invoice}/document", headers=AGENCY)
    assert link.status_code == 200 and "attachment" in link.json()["url"]
    a, h = admin(portal, "scan-e2e-root")  # the admin list shows the newest attempt (outcome, reason, /URI flag)
    listed = [r for r in a.get(ADMIN_INV, headers=h).json()["invoices"] if r["id"] == invoice]
    assert listed and {k: listed[0]["scan"][k] for k in ("outcome", "reason", "uri")} == \
        {"outcome": "pass", "reason": None, "uri": False}
    assert listed[0]["scan"]["attempts"] >= 1
