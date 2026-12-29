"""app.backup.media_files on a real schema: at an older migration and at the newest one. Invented files only."""

import json
import secrets

import psycopg
import pytest

from app.backup import media_files
from tests.backup.test_restore_links import disposable, people
from tests.integration import requires_db

pytestmark = requires_db
BASE = "https://media.invalid"
# Columns whose name looks like a file, and are none in a bucket.
NOT_FILES = {
    "streamers.custom_page_path", "legal_documents.public_path",  # paths of the website
    "legal_document_kinds.document_key", "legal_documents.document_key", "legal_acceptances.document_key",
    "legal_acceptances.document_id", "donation_intents.viewer_terms_document_id",  # legal texts are in the repository
    "ledger_settlement_transfer_deductions.document_id",  # the owner's documents are not in a bucket
    "jobs.dedupe_key", "realtime_outbox.coalesce_key", "agency_invoices.idempotency_key",
    "agency_invoice_payment_references.reference_key", "webauthn_credentials.public_key",
}


@pytest.fixture(scope="module", params=["0046", "head"])
def restored(request):
    with disposable(request.param) as made:
        yield request.param, *made


def file_columns(conn) -> set[str]:
    return {r[0] for r in conn.execute("""
        SELECT c.table_name || '.' || c.column_name FROM information_schema.columns c
        JOIN information_schema.tables t USING (table_schema, table_name)
        WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
          AND c.column_name ~ '(_url|_path|_key|_file|_object|variants|document_id)$'""")} - NOT_FILES


def test_every_column_that_can_name_a_file_is_read(restored):
    revision, _, dsn = restored
    if revision != "head":
        pytest.skip("the newest schema has every column")
    with psycopg.connect(dsn) as conn:
        assert file_columns(conn) == set(media_files.REFERENCES)
        conn.execute("ALTER TABLE public.agencies ADD COLUMN logo_key text")
        assert file_columns(conn) - set(media_files.REFERENCES) == {"agencies.logo_key"}  # a new one is noticed
        conn.rollback()


def test_a_file_missing_from_the_listing_is_named_and_the_run_changes_nothing(restored, tmp_path, capsys):
    revision, name, dsn = restored
    kept, gone = (f"creator-assets/{'0' * 8}-0000-4000-8000-{'0' * 12}/logo/{c * 64}.webp" for c in "ab")
    slug = f"files-{secrets.token_hex(4)}"
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, brand_logo_url, background_url) "
                     "VALUES (%s, 'Files', %s, %s)", (slug, f"{BASE}/{kept}", f"{BASE}/{gone}"))
    listing = tmp_path / "listing"

    def run(*keys: str, database: str = name) -> tuple[int, str]:
        listing.write_text("\n".join(keys))
        code = media_files.main(["--dsn", dsn, "--confirm-database", database, "--media-base", BASE,
                                 "--listing", str(listing)])
        return code, capsys.readouterr().out

    code, out = run(kept)
    result = json.loads(out)
    assert code == 1 and result["missing"] == [{"key": gone, "why": ["streamers.background_url"]}]
    assert result["database"]["name"] == name and bool(result["absent"]) == (revision != "head")
    assert run(kept, gone)[0] == 0
    assert run(kept, gone, database="another") == (2, "")


def test_unpaid_donations_and_rejected_invoices_are_reported_apart(restored, tmp_path, capsys):
    revision, name, dsn = restored
    if revision != "head":
        pytest.skip("agency invoices are newer")
    with psycopg.connect(dsn, autocommit=True) as conn:
        p = people(conn)
        voice = {s: f"voice-messages/{s}_1700000000000_{'a' * 32}.webm" for s in ("failed", "pending", "success")}
        for status, key in voice.items():
            conn.execute("INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, "
                         "amount_inr, payment_status, voice_message_url) VALUES (%s, %s, 'D', 5, 'INR', 5, %s, %s)",
                         (p["creator"], f"files-{p['tag']}-{status}", status, f"{BASE}/{key}"))
        for state in ("clean", "quarantined", "rejected"):
            conn.execute("INSERT INTO public.agency_invoices (agency_id, submitted_by, currency, amount_minor, "
                         "invoice_number, invoice_date, legal_name, billing_address, document_id, "
                         "document_sha256, document_size, document_state, idempotency_key, request_hash) "
                         "VALUES (%s, %s, 'INR', 100, %s, "
                         "current_date, 'L', 'B', gen_random_uuid(), %s, 10, %s, %s, %s)",
                         (p["agency"], p["account"], state, secrets.token_hex(32), state, f"files-{state}",
                          secrets.token_hex(32)))
    media, invoices = tmp_path / "media", tmp_path / "invoices"
    media.write_text("hypersounds/unused.mp3")
    invoices.write_text("agency-invoices/other.pdf")
    assert media_files.main(["--dsn", dsn, "--confirm-database", name, "--media-base", BASE, "--listing", str(media),
                             "--invoice-listing", str(invoices)]) == 1
    result = json.loads(capsys.readouterr().out)
    missing = [m["key"] for m in result["missing"]]
    assert voice["success"] in missing
    assert [m["key"] for m in result["missing_unpaid"]] == [voice["failed"], voice["pending"]]
    assert sorted(k.split("/")[0] for k in missing if k.startswith("agency-")) == [
        "agency-invoices", "agency-invoices-quarantine"]
    assert (result["invoices_rejected"], result["names"]["agency_invoices.document_id"]) == (1, 2)
