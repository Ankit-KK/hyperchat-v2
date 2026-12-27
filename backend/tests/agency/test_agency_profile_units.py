"""Partner Program 11.14: the profile's request rules and the logo's storage rules, without a database."""

import asyncio

import pytest
from pydantic import ValidationError

from app.agency.profile import ProfilePatch
from app.storage.memory import InMemoryObjectStore
from app.storage.r2 import (
    AGENCY_LOGO_KEY,
    AGENCY_LOGO_SECONDS,
    WRITABLE_KEY,
    R2Config,
    R2Store,
    StorageError,
    agency_logo_link,
    check_agency_logo_key,
    image_url,
)

AGENCY = "12345678-1234-1234-1234-123456789abc"
KEY = f"agency-assets/{AGENCY}/logo/{'a' * 64}.webp"


def test_only_the_fields_that_were_sent_reach_the_database():
    assert ProfilePatch().database_patch() == {}
    assert ProfilePatch(website=None).database_patch() == {"website": None}
    assert ProfilePatch(description="Hello").database_patch() == {"description": "Hello"}
    patch = ProfilePatch(contact={"name": " Ravi ", "email": "RAVI@Example.Invalid"}).database_patch()
    assert patch == {"contact_name": "Ravi", "contact_email": "ravi@example.invalid", "contact_phone": None}
    both = ProfilePatch(website="https://x.example", social_links=["https://a.example", " "]).database_patch()
    assert both == {"website": "https://x.example", "social_links": ["https://a.example"]}


@pytest.mark.parametrize("data", [
    {"organization_name": "X"}, {"name": "X"}, {"country_code": "IN"}, {"logo": "x"}, {"representative_name": "X"},
    {"website": "http://x.example"}, {"website": "https://x y.example"}, {"website": "https://x.example/" + "a" * 300},
    {"social_links": ["https://x.example"] * 6}, {"social_links": ["http://x.example"]}, {"social_links": None},
    {"description": ""}, {"description": None}, {"description": "a\x07b"}, {"description": "a" * 2001},
    {"contact": {"name": "A"}}, {"contact": {"name": "A", "email": "nope"}}, {"contact": {"name": "", "email": "a@b.co"}},
    {"contact": {"name": "A\nB", "email": "a@b.invalid"}}, {"contact": {"name": "A", "email": "a@b.invalid",
                                                                           "phone": "12"}},
    {"contact": {"name": "A", "email": "a@b.invalid", "phone": "+91 (98765) 4321x"}},
    {"contact": {"name": "A", "email": "a@b.invalid", "extra": 1}},
])
def test_invalid_or_read_only_input_is_refused(data):
    with pytest.raises(ValidationError):
        ProfilePatch(**data)


def test_a_null_contact_is_refused_when_the_patch_is_built():
    with pytest.raises(ValueError):
        ProfilePatch(contact=None).database_patch()


def test_valid_phone_numbers_pass():
    for phone in ("+91 98765 43210", "98765-43210", "(022) 5550100", "+1 415 555 0100"):
        assert ProfilePatch(contact={"name": "A", "email": "a@b.invalid", "phone": phone}).contact.phone == phone


def test_line_breaks_are_kept_in_a_description_only():
    assert ProfilePatch(description="one\r\ntwo\nthree").description == "one\r\ntwo\nthree"


def test_the_logo_key_is_one_agencys_content_addressed_webp():
    assert AGENCY_LOGO_KEY.match(KEY) and WRITABLE_KEY.match(KEY)
    for bad in (KEY.replace(".webp", ".png"), KEY.replace("a" * 64, "a" * 63), KEY + "/x", "agency-assets/x/logo/y.webp",
                f"agency-assets/{AGENCY}/background/{'a' * 64}.webp", KEY.replace("agency-assets", "creator-assets")):
        assert not AGENCY_LOGO_KEY.match(bad), bad
        with pytest.raises(ValueError):
            check_agency_logo_key(bad)


def test_a_logo_is_signed_for_ten_minutes_by_its_own_signer_only():
    store = InMemoryObjectStore(public_base="https://media.example.test")
    link = agency_logo_link(store, KEY)
    assert link and f"X-Amz-Expires={AGENCY_LOGO_SECONDS}" in link and AGENCY_LOGO_SECONDS == 600
    assert image_url(store, store.public_url(KEY)) is None  # the long-lived picture signer refuses it
    assert agency_logo_link(store, None) is None and agency_logo_link(None, KEY) is None
    assert agency_logo_link(store, "creator-assets/x.webp") is None  # never another kind of object
    store.can_sign = False
    assert agency_logo_link(store, KEY) is None  # a store that cannot sign yields no link, never a bare URL


def test_the_store_reads_only_agency_logo_keys_and_never_past_the_cap():
    for store in (InMemoryObjectStore(public_base="https://media.example.test"),
                  R2Store(R2Config("https://e", "media", "https://m", "k", "s"), client=object())):
        for bad in (f"creator-assets/{AGENCY}/logo/{'a' * 64}.webp", "voice-messages/x.webm", KEY + "/../x", ""):
            with pytest.raises(ValueError):  # refused before any call to the store
                asyncio.run(store.get_agency_logo(bad, max_bytes=10))
    store = InMemoryObjectStore(public_base="https://media.example.test")
    asyncio.run(store.put_object(KEY, b"0123456789", content_type="image/webp"))
    assert asyncio.run(store.get_agency_logo(KEY, max_bytes=10)) == b"0123456789"
    with pytest.raises(StorageError, match="too_large"):
        asyncio.run(store.get_agency_logo(KEY, max_bytes=9))


def test_the_store_writes_and_deletes_only_agency_logo_keys():
    store = InMemoryObjectStore(public_base="https://media.example.test")
    asyncio.run(store.put_object(KEY, b"x", content_type="image/webp"))
    assert KEY in store.objects
    asyncio.run(store.delete_agency_logo(KEY))
    assert KEY not in store.objects and store.deleted == [KEY]
    with pytest.raises(ValueError):
        asyncio.run(store.delete_agency_logo(f"creator-assets/{AGENCY}/logo/{'a' * 64}.webp"))
    with pytest.raises(ValueError):
        asyncio.run(store.put_object(f"agency-assets/{AGENCY}/other/{'a' * 64}.webp", b"x", content_type="image/webp"))
