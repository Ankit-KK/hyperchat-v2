"""app.backup.media_files on a real schema: at an older migration and at the newest one. Invented files only."""

import json
import secrets

import psycopg
import pytest

from app.backup import media_files
from tests.backup.test_restore_links import disposable
from tests.integration import requires_db

pytestmark = requires_db
BASE = "https://media.invalid"
# Columns whose name looks like a file, and are none in a bucket.
NOT_FILES = {"streamers.custom_page_path", "legal_documents.public_path"}


@pytest.fixture(scope="module", params=["0046", "head"])
def restored(request):
    with disposable(request.param) as made:
        yield request.param, *made


def test_every_column_that_can_name_a_file_is_read(restored):
    revision, _, dsn = restored
    if revision != "head":
        pytest.skip("the newest schema has every column")
    with psycopg.connect(dsn) as conn:
        found = {r[0] for r in conn.execute("""
            SELECT c.table_name || '.' || c.column_name FROM information_schema.columns c
            JOIN information_schema.tables t USING (table_schema, table_name)
            WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
              AND c.column_name ~ '(_url|_path|variants|audio_key|image_key|document_id)$'""")}
    assert found - NOT_FILES == set(media_files.REFERENCES)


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
