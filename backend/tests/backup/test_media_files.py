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
NAMED = {"donations.voice_message_url": [(f"{BASE}/{VOICE}", False)],
         "donations.hypersound_url": [(f"{BASE}/{SOUND}", False)],
         "streamers.brand_logo_url": [(f"{BASE}/{LOGO}", False)],
         "creator_image_uploads.variants": [(LOGO, False)],
         "agency_invoices.document_id": [(INVOICE, False)]}
ALL = {VOICE, LOGO, SOUND}


def test_every_named_file_is_listed():
    result = compare(NAMED, BASE, ALL | {"hypersounds/unused.mp3"}, {INVOICE})
    assert result == {"named": 4, "names": dict.fromkeys(NAMED, 1), "missing": [], "missing_unpaid": [],
                      "elsewhere": {},
                      "invoices_not_checked": 0, "invoices_rejected": 0, "listed": 5, "listed_not_named": 1, "ok": True}


@pytest.mark.parametrize("named", [{}, {"streamers.brand_logo_url": [], "donations.media_url": []},
                                   {"agency_invoices.document_id": [(None, False)]}])
def test_a_database_that_names_no_file_is_never_ok(named):
    result = compare(named, BASE, ALL, {INVOICE})
    assert (result["named"], result["ok"]) == (0, False) and result["names"] == dict.fromkeys(named, 0)


def test_files_of_unpaid_donations_are_named_apart_unless_something_else_needs_them():
    late = VOICE.replace("asha", "late")
    named = {**NAMED, "donations.media_url": [(f"{BASE}/{late}", True), (f"{BASE}/{SOUND}", True)]}
    result = compare(named, BASE, ALL, {INVOICE})
    assert result["missing_unpaid"] == [{"key": late, "why": ["donations.media_url"]}]
    assert (result["missing"], result["ok"]) == ([], True)
    result = compare(named, BASE, ALL - {SOUND}, {INVOICE})  # a paid donation names it too
    assert result["missing"] == [{"key": SOUND, "why": ["donations.hypersound_url", "donations.media_url"]}]
    assert len(result["missing_unpaid"]) == 1 and result["ok"] is False


def test_a_rejected_invoice_is_counted_and_not_looked_for():
    result = compare({**NAMED, "agency_invoices.document_id": [(INVOICE, False), (None, False)]}, BASE, ALL, {INVOICE})
    assert (result["invoices_rejected"], result["names"]["agency_invoices.document_id"], result["ok"]) == (1, 1, True)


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
    result = compare({"donations.media_url": [(url, False)]}, BASE, ALL, None)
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
