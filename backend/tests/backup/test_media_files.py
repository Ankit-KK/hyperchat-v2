"""The files that a database names, compared with a bucket's listing (app.backup.media_files). Invented files only."""

import pytest

from app.backup import media_files
from app.backup.media_files import BadListing, compare, main, read_listing

BASE = "https://media.invalid"
CREATOR = "00000000-0000-4000-8000-0000000000c1"
VOICE = f"voice-messages/asha_1700000000000_{'a' * 32}.webm"
LOGO = f"creator-assets/{CREATOR}/logo/{'b' * 64}.webp"
SOUND = "hypersounds/air horn.mp3"
INVOICE = f"agency-invoices/{CREATOR}/{CREATOR}.pdf"
NAMED = {"donations.voice_message_url": [f"{BASE}/{VOICE}"], "donations.hypersound_url": [f"{BASE}/{SOUND}"],
         "streamers.brand_logo_url": [f"{BASE}/{LOGO}"], "creator_image_uploads.variants": [LOGO],
         "agency_invoices.document_id": [INVOICE]}
ALL = {VOICE, LOGO, SOUND}


def test_every_named_file_is_listed():
    result = compare(NAMED, BASE, ALL | {"hypersounds/unused.mp3"}, {INVOICE})
    assert result == {"named": 4, "missing": [], "elsewhere": {}, "invoices_not_checked": 0, "listed": 5,
                      "listed_not_named": 1, "ok": True}


@pytest.mark.parametrize("gone,why", [
    (VOICE, ["donations.voice_message_url"]), (SOUND, ["donations.hypersound_url"]),
    (LOGO, ["creator_image_uploads.variants", "streamers.brand_logo_url"])])
def test_a_deleted_file_is_named_with_every_column_that_names_it(gone, why):
    result = compare(NAMED, BASE, ALL - {gone}, {INVOICE})
    assert (result["missing"], result["ok"]) == ([{"key": gone, "why": why}], False)


def test_invoices_are_looked_up_in_their_own_bucket_only():
    assert compare(NAMED, BASE, ALL | {INVOICE}, {"other.pdf"})["missing"] == [
        {"key": INVOICE, "why": ["agency_invoices.document_id"]}]
    result = compare(NAMED, BASE, ALL, None)  # no invoice listing: said, never counted as well
    assert (result["invoices_not_checked"], result["missing"], result["ok"]) == (1, [], False)


@pytest.mark.parametrize("url", ["https://old-host.invalid/a.mp3", f"{BASE}.evil.invalid/{VOICE}", "/sounds/a.mp3",
                                 f"{BASE}/{VOICE}?x=1", f"{BASE}/a/../{VOICE}"])
def test_a_url_that_is_not_a_file_of_this_bucket_is_counted_never_passed(url):
    result = compare({"donations.media_url": [url]}, BASE, ALL, None)
    assert (result["elsewhere"], result["missing"], result["ok"]) == ({"donations.media_url": 1}, [], False)


def test_an_empty_or_unreadable_listing_and_a_wrong_base_are_refused_before_the_database(tmp_path, capsys):
    empty, good = tmp_path / "empty", tmp_path / "good"
    empty.write_text("\n")
    good.write_bytes(f"{SOUND}\r\n{VOICE}\n".encode())
    assert read_listing(str(good)) == {SOUND, VOICE}
    with pytest.raises(BadListing):
        read_listing(str(empty))
    args = ["--dsn", "never-opened", "--confirm-database", "x", "--media-base"]
    assert main([*args, BASE, "--listing", str(empty)]) == 2
    assert main([*args, BASE, "--listing", str(tmp_path / "none")]) == 2
    assert main([*args, BASE, "--listing", str(good), "--invoice-listing", str(empty)]) == 2
    assert main([*args, "http://media.invalid", "--listing", str(good)]) == 2
    assert capsys.readouterr().out == ""


def test_the_references_are_read_only():
    assert all(q.strip().startswith("SELECT") for _, _, _, q in media_files.REFERENCES.values())
