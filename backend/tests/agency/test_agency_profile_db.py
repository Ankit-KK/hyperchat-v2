"""Partner Program 11.14 (migration 0119): the agency's private profile and contacts. Real app, scratch database,
synthetic rows only; the media store is in memory."""

import io

import psycopg
import pytest
from PIL import Image
from psycopg.types.json import Jsonb

from app.storage.memory import InMemoryObjectStore
from app.storage.r2 import image_url
from tests.agency.test_agency_applications_db import apply
from tests.agency.test_agency_commission_rates_db import admin, admin_id
from tests.agency.test_agency_portal_db import AGENCY, PASSWORD, owner, portal  # noqa: F401 (portal: the fixture)
from tests.integration import DOMAIN, db, fixture_db, new_browser, requires_db, signed_in
from tests.onboarding.conftest import set_enforcement
from tests.onboarding.tiff import TIFF

pytestmark = requires_db
BASE = "https://media.example.test"
URL = "/api/v1/agency/profile"
ADMIN_AG = "/api/v1/admin/agencies"
REFUSED = psycopg.errors.InsufficientPrivilege


@pytest.fixture
def pp(portal):  # noqa: F811
    portal.store = portal.app_state.uploads.store = InMemoryObjectStore(public_base=BASE)
    yield portal


def png(size=(600, 400), color=(200, 30, 30)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def put_logo(b, headers, data, ctype="image/png"):
    return b.put(f"{URL}/logo", content=data, headers={**headers, "content-type": ctype})


def account_of(agency_id: str) -> str:
    with fixture_db() as conn:
        return str(conn.execute("SELECT id FROM public.agency_accounts WHERE agency_id = %s",
                                (agency_id,)).fetchone()[0])


def events_of(agency_id: str) -> list[list[str]]:
    with fixture_db() as conn:
        return [r[0] for r in conn.execute("SELECT fields FROM public.agency_profile_events WHERE agency_id = %s "
                                           "ORDER BY created_at, id", (agency_id,))]


def get(b) -> dict:
    r = b.get(URL, headers=AGENCY)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    return r.json()["profile"]


def test_the_owner_reads_the_profile_seeded_from_the_application(pp):
    b, headers, agency_id = owner(pp, "agp-read")
    profile = get(b)
    assert profile["organization"] == {"name": "Northwind Talent", "country_code": "IN", "status": "active"}
    assert profile["website"] == "https://northwind.example"
    assert profile["social_links"] == ["https://x.example/northwind"]
    assert profile["description"] == "We manage twelve gaming creators.\nMostly Hindi streams."
    assert profile["contact"] == {"name": "Asha Rao", "email": "agp-read" + DOMAIN, "phone": None}
    assert profile["logo"] is None
    assert events_of(agency_id) == []  # seeding is not a change
    assert new_browser(pp).get(URL, headers=AGENCY).status_code == 401


def test_a_patch_changes_only_what_is_sent_and_records_the_field_names_alone(pp):
    b, headers, agency_id = owner(pp, "agp-patch")
    r = b.patch(URL, json={"website": None, "description": "A new description"}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["changed"] == ["website", "description"]
    profile = r.json()["profile"]
    assert profile["website"] is None and profile["description"] == "A new description"
    assert profile["social_links"] == ["https://x.example/northwind"] and profile["contact"]["name"] == "Asha Rao"
    assert events_of(agency_id) == [["website", "description"]]
    again = b.patch(URL, json={"description": "A new description"}, headers=headers)  # nothing changes: nothing written
    assert again.status_code == 200 and again.json()["changed"] == []
    assert events_of(agency_id) == [["website", "description"]]
    links = b.patch(URL, json={"social_links": []}, headers=headers)
    assert links.json()["changed"] == ["social_links"] and links.json()["profile"]["social_links"] == []
    assert b.patch(URL, json={}, headers=headers).json()["changed"] == []
    with fixture_db() as conn:  # the audit row holds names: no column could hold a value
        cols = {r[0] for r in conn.execute("SELECT column_name FROM information_schema.columns "
                                           "WHERE table_name = 'agency_profile_events'")}
    assert cols == {"id", "agency_id", "actor_account_id", "fields", "created_at"}


def test_the_contact_never_changes_the_sign_in_address(pp):
    b, headers, agency_id = owner(pp, "agp-contact")
    contact = {"name": "Ravi Kumar", "email": "RAVI.K" + DOMAIN.upper(), "phone": "+91 98765 43210"}
    r = b.patch(URL, json={"contact": contact}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()["changed"] == ["contact_name", "contact_email", "contact_phone"]
    assert r.json()["profile"]["contact"] == {"name": "Ravi Kumar", "email": "ravi.k" + DOMAIN,
                                              "phone": "+91 98765 43210"}
    with fixture_db() as conn:
        assert conn.execute("SELECT email FROM public.agency_accounts WHERE agency_id = %s",
                            (agency_id,)).fetchone()[0] == "agp-contact" + DOMAIN
        assert conn.execute("SELECT contact_email FROM public.agency_applications WHERE agency_id = %s",
                            (agency_id,)).fetchone()[0] == "agp-contact" + DOMAIN
    again = new_browser(pp)
    assert again.post("/api/v1/agency/auth/login", json={"email": "agp-contact" + DOMAIN, "password": PASSWORD},
                      headers=AGENCY).status_code == 200
    assert new_browser(pp).post("/api/v1/agency/auth/login", json={"email": "ravi.k" + DOMAIN, "password": PASSWORD},
                                headers=AGENCY).status_code == 401
    cleared = b.patch(URL, json={"contact": {"name": "Ravi Kumar", "email": "ravi.k" + DOMAIN}}, headers=headers)
    assert cleared.json()["changed"] == ["contact_phone"] and cleared.json()["profile"]["contact"]["phone"] is None


@pytest.mark.parametrize("patch", [
    {"organization_name": "Other Name"}, {"name": "Other Name"}, {"country_code": "US"}, {"organization_type": "agency"},
    {"representative_name": "Someone"}, {"logo": "x"}, {"contact_email": "a@b.invalid"},
    {"website": "http://insecure.example"}, {"website": "https://a b.example"}, {"website": "https://x.example/" + "a" * 300},
    {"social_links": ["https://x.example/a"] * 6}, {"social_links": ["ftp://x.example"]}, {"social_links": None},
    {"description": ""}, {"description": None}, {"description": "bad\x07text"}, {"description": "x" * 2001},
    {"contact": None}, {"contact": {"name": "A"}}, {"contact": {"name": "A", "email": "not-an-email"}},
    {"contact": {"name": "A", "email": "a@b.invalid", "phone": "abc"}},
    {"contact": {"name": "A\x07", "email": "a@b.invalid"}}, {"contact": {"name": "A", "email": "a@b.invalid", "x": 1}},
])
def test_read_only_fields_and_invalid_values_are_refused_and_change_nothing(pp, patch):
    b, headers, agency_id = owner(pp, "agp-bad")
    before = get(b)
    assert b.patch(URL, json=patch, headers=headers).status_code == 422
    assert get(b) == before and events_of(agency_id) == []


def test_a_write_needs_the_agency_origin_and_csrf_and_a_session(pp):
    b, headers, _ = owner(pp, "agp-csrf")
    assert b.patch(URL, json={"description": "x"}, headers=AGENCY).status_code == 403  # no CSRF token
    assert b.patch(URL, json={"description": "x"},
                   headers={"x-csrf-token": headers["x-csrf-token"], "origin": "https://evil.example"}).status_code == 403
    assert b.put(f"{URL}/logo", content=png(), headers={**AGENCY, "content-type": "image/png"}).status_code == 403
    assert new_browser(pp).patch(URL, json={"description": "x"}, headers=headers).status_code == 401
    creator = new_browser(pp)
    signed_in(creator, "agp-csrf-creator" + DOMAIN)  # a creator's session is no agency session
    assert creator.get(URL, headers=AGENCY).status_code == 401


def test_each_agency_sees_and_changes_only_its_own_profile(pp):
    b1, h1, a1 = owner(pp, "agp-one")
    b2, h2, a2 = owner(pp, "agp-two")
    assert b1.patch(URL, json={"description": "Only the first"}, headers=h1).status_code == 200
    assert get(b2)["description"] == "We manage twelve gaming creators.\nMostly Hindi streams."
    assert get(b1)["contact"]["email"] == "agp-one" + DOMAIN and get(b2)["contact"]["email"] == "agp-two" + DOMAIN
    assert events_of(a1) == [["description"]] and events_of(a2) == []
    assert b2.patch(URL, json={"website": None}, headers=h2).json()["profile"]["description"].startswith("We manage")
    assert events_of(a1) == [["description"]]


def test_a_restricted_agency_is_refused_and_a_suspended_one_may_edit(pp):
    b, headers, agency_id = owner(pp, "agp-state")
    a, h = admin(pp, "agp-state-root")
    r = a.post(f"{ADMIN_AG}/{agency_id}/suspend", json={"cause": "admin_decision", "note": "review"}, headers=h)
    assert r.status_code == 200, r.text
    assert b.patch(URL, json={"description": "Edited while suspended"}, headers=headers).status_code == 200
    assert a.post(f"{ADMIN_AG}/{agency_id}/reinstate", json={"note": "ok"}, headers=h).status_code == 200
    assert a.post(f"{ADMIN_AG}/{agency_id}/close", json={"cause": "agency_request", "note": "ended"},
                  headers=h).status_code == 200
    restricted = new_browser(pp)
    login = restricted.post("/api/v1/agency/auth/login", json={"email": "agp-state" + DOMAIN, "password": PASSWORD},
                            headers=AGENCY)
    assert login.status_code == 200
    rh = {**AGENCY, "x-csrf-token": login.json()["csrf_token"]}
    assert restricted.get("/api/v1/agency/me", headers=AGENCY).json()["agency"]["portal_access"] == "restricted"
    for r in (restricted.get(URL, headers=AGENCY), restricted.patch(URL, json={"description": "x"}, headers=rh),
              put_logo(restricted, rh, png()), restricted.get(f"{URL}/logo", headers=AGENCY)):
        assert r.status_code == 403 and r.json()["error"].startswith("This closed agency"), r.text
    with db() as conn:  # the database refuses it as well, whatever reaches it
        assert conn.execute("SELECT o_result FROM public.agency_profile_update(%s, %s)",
                            (account_of(agency_id), Jsonb({"description": "x"}))).fetchone()[0] == "not_full"
        assert conn.execute("SELECT o_result FROM public.agency_profile_logo_set(%s, %s)",
                            (account_of(agency_id), Jsonb([]))).fetchone()[0] == "not_full"
    assert events_of(agency_id) == [["description"]]


def test_an_administrator_reads_the_profile_and_the_change_log(pp):
    b, headers, agency_id = owner(pp, "agp-admin")
    b.patch(URL, json={"website": None, "contact": {"name": "Z", "email": "z@x.invalid"}}, headers=headers)
    a, h = admin(pp, "agp-admin-root")
    r = a.get(f"{ADMIN_AG}/{agency_id}/profile")
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
    assert r.json()["profile"]["contact"]["email"] == "z@x.invalid"
    assert [c["fields"] for c in r.json()["changes"]] == [["website", "contact_name", "contact_email"]]
    assert "Northwind" not in str(r.json()["changes"])  # names of fields only
    assert a.get(f"{ADMIN_AG}/00000000-0000-0000-0000-000000000000/profile").status_code == 404
    assert a.get(f"{ADMIN_AG}/not-a-uuid/profile").status_code == 404
    creator = new_browser(pp)
    signed_in(creator, "agp-admin-creator" + DOMAIN)
    assert creator.get(f"{ADMIN_AG}/{agency_id}/profile").status_code == 403
    assert b.get(f"{ADMIN_AG}/{agency_id}/profile", headers=AGENCY).status_code in (401, 403)  # not an admin session


def test_the_database_alone_decides_who_may_write(pp):
    b, headers, agency_id = owner(pp, "agp-grants")
    acct = account_of(agency_id)
    patch = Jsonb({"description": "direct"})
    for role in ("hyperchat_worker", "hyperchat_auth", "hyperchat_readonly"):
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT * FROM public.agency_profile_update(%s, %s)", (acct, patch))
        with pytest.raises(REFUSED), db(role) as conn:
            conn.execute("SELECT * FROM public.agency_profile_logo_set(%s, %s)", (acct, Jsonb([])))
    for sql in ("UPDATE public.agency_profiles SET website = NULL", "DELETE FROM public.agency_profiles",
                "INSERT INTO public.agency_profile_events (agency_id, actor_account_id, fields) "
                "SELECT agency_id, id, ARRAY['website'] FROM public.agency_accounts",
                "UPDATE public.agency_profile_events SET fields = ARRAY['logo']"):
        with pytest.raises(REFUSED), db() as conn:
            conn.execute(sql)
    with db() as conn:  # the runtime role reads both records
        assert conn.execute("SELECT count(*) FROM public.agency_profiles WHERE agency_id = %s",
                            (agency_id,)).fetchone()[0] == 1
        assert conn.execute("SELECT o_result FROM public.agency_profile_update(%s, %s)",
                            (agency_id, patch)).fetchone()[0] == "not_authorized"  # an agency id is no account
        assert conn.execute("SELECT o_result FROM public.agency_profile_update(%s, %s)",
                            (acct, Jsonb({"unknown": 1}))).fetchone()[0] == "bad_request"
        assert conn.execute("SELECT o_result FROM public.agency_profile_update(%s, %s)",
                            (acct, Jsonb(["x"]))).fetchone()[0] == "bad_request"
        assert conn.execute("SELECT o_result FROM public.agency_profile_update(%s, %s)",
                            (acct, Jsonb({"website": 5}))).fetchone()[0] == "bad_request"
        assert conn.execute("SELECT o_result FROM public.agency_profile_update(%s, %s)",
                            (acct, Jsonb({"description": ""}))).fetchone()[0] == "bad_request"  # the CHECK, as a code
    assert events_of(agency_id) == []
    with fixture_db() as conn:  # append-only for every role, the owner included
        conn.execute("SELECT public.agency_profile_update(%s, %s)", (acct, patch))
        for sql in ("UPDATE public.agency_profile_events SET fields = ARRAY['logo']",
                    "DELETE FROM public.agency_profile_events", "TRUNCATE public.agency_profile_events"):
            with pytest.raises(REFUSED):
                conn.execute(sql)
        conn.execute("UPDATE public.agency_accounts SET is_active = false WHERE id = %s", (acct,))
        assert conn.execute("SELECT o_result FROM public.agency_profile_update(%s, %s)",
                            (acct, patch)).fetchone()[0] == "not_authorized"  # an inactive account


def test_a_new_approval_seeds_the_profile_from_its_application(pp):
    a, h = admin(pp, "agp-seed-root")
    aid = apply(pp, "agp-seed", website=None, social_links=[])
    assert a.post(f"/api/v1/admin/agency-applications/{aid}/approve", headers=h).status_code == 200
    with fixture_db() as conn:
        assert conn.execute("SELECT p.website, p.social_links, p.description, p.contact_name, p.contact_email, "
                            "p.contact_phone, p.logo_variants FROM public.agency_profiles p JOIN "
                            "public.agency_applications a ON a.agency_id = p.agency_id WHERE a.id = %s",
                            (aid,)).fetchone() == (None, [], "We manage twelve gaming creators.\nMostly Hindi streams.",
                                                   "Asha Rao", "agp-seed" + DOMAIN, None, None)


# ── the logo ─────────────────────────────────────────────────────────────────────────────────────────────────────

def logo_keys(store, agency_id: str) -> list[str]:
    return sorted(k for k in store.objects if k.startswith(f"agency-assets/{agency_id}/logo/"))


def test_a_logo_is_checked_re_encoded_stored_privately_and_shown_as_a_short_lived_link(pp):
    b, headers, agency_id = owner(pp, "agp-logo")
    original = png((1500, 1000))
    r = put_logo(b, headers, original)
    assert r.status_code == 200, r.text
    profile = r.json()["profile"]
    assert r.json()["changed"] == ["logo"] and r.headers["cache-control"] == "no-store"
    keys = logo_keys(pp.store, agency_id)
    assert len(keys) == 2 and set(pp.store.objects) == set(keys)  # the original upload is never stored
    for key in keys:
        obj = pp.store.objects[key]
        assert obj.content_type == "image/webp" and Image.open(io.BytesIO(obj.data)).format == "WEBP"
        assert not Image.open(io.BytesIO(obj.data)).getexif()  # no metadata survives
    logo = profile["logo"]
    assert logo["expires_in"] == 600 and (logo["width"], logo["height"]) == (1024, 683)
    assert logo["url"].startswith(f"https://r2.example.test/bucket/agency-assets/{agency_id}/logo/")
    assert "X-Amz-Expires=600" in logo["url"] and BASE not in logo["url"]
    assert get(b)["logo"]["url"] != "" and events_of(agency_id) == [["logo"]]
    assert image_url(pp.store, pp.store.public_url(keys[0])) is None  # the picture signer refuses a logo
    with fixture_db() as conn:
        stored = conn.execute("SELECT logo_variants FROM public.agency_profiles WHERE agency_id = %s",
                              (agency_id,)).fetchone()[0]
    assert {v["key"] for v in stored} == set(keys) and all(set(v) == {"key", "width", "height", "bytes"} for v in stored)
    a, h = admin(pp, "agp-logo-root")
    assert a.get(f"{ADMIN_AG}/{agency_id}/profile").json()["profile"]["logo"]["url"].startswith("https://r2.example.test/")


def assert_logo(r, data: bytes) -> None:
    assert r.status_code == 200 and r.content == data, r.text[:200]
    assert r.headers["content-type"] == "image/webp" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["cache-control"] == "private, no-store"
    assert r.headers["cross-origin-resource-policy"] == "same-origin"
    assert not {"etag", "last-modified", "location"} & set(r.headers)
    assert "agency-assets" not in str(r.headers) and "r2.example.test" not in str(r.headers)


def stored_logo(store, agency_id: str) -> bytes:
    with fixture_db() as conn:
        variants = conn.execute("SELECT logo_variants FROM public.agency_profiles WHERE agency_id = %s",
                                (agency_id,)).fetchone()[0]
    return store.objects[variants[0]["key"]].data


def test_the_logo_is_read_by_its_own_agency_and_by_an_administrator_only(pp):
    b1, h1, a1 = owner(pp, "agp-pic1")
    b2, h2, a2 = owner(pp, "agp-pic2")
    a, h = admin(pp, "agp-pic-root")
    creator, signed_out = new_browser(pp), new_browser(pp)
    signed_in(creator, "agp-pic-creator" + DOMAIN)
    logo1, logo2 = f"{ADMIN_AG}/{a1}/logo", f"{ADMIN_AG}/{a2}/logo"
    assert b1.get(f"{URL}/logo", headers=AGENCY).status_code == 404 and a.get(logo1).status_code == 404  # none yet
    assert put_logo(b1, h1, png((300, 300), (10, 20, 30))).status_code == 200
    mine = stored_logo(pp.store, a1)
    assert_logo(b1.get(f"{URL}/logo", headers=AGENCY), mine)
    assert_logo(a.get(logo1), mine)
    # another agency gets its own (first none, then its own picture), whatever it adds to the request
    assert b2.get(f"{URL}/logo", params={"agency_id": a1, "key": logo_keys(pp.store, a1)[0]},
                  headers=AGENCY).status_code == 404
    assert put_logo(b2, h2, png((300, 300), (200, 200, 20))).status_code == 200
    other = stored_logo(pp.store, a2)
    assert other != mine
    assert_logo(b2.get(f"{URL}/logo", params={"agency_id": a1}, headers=AGENCY), other)
    assert_logo(a.get(logo2), other)
    # nobody else
    for b in (creator, signed_out):
        assert b.get(f"{URL}/logo", headers=AGENCY).status_code == 401
    assert signed_out.get(logo1).status_code == 401 and creator.get(logo1).status_code == 403
    for b in (b1, b2):  # an agency session is no administrator's, its own agency included
        assert b.get(logo1, headers=AGENCY).status_code in (401, 403)
    for unknown in ("00000000-0000-0000-0000-000000000000", "not-a-uuid"):
        assert a.get(f"{ADMIN_AG}/{unknown}/logo").status_code == 404
    with fixture_db() as conn:  # an administrator who lost the role
        conn.execute("UPDATE public.users SET role = 'user' WHERE email = %s", ("agp-pic-root" + DOMAIN,))
    assert a.get(logo1).status_code in (401, 403)


@pytest.mark.parametrize("broken", ["no store", "store down", "object gone", "too large", "another agency's key"])
def test_a_logo_that_cannot_be_read_is_503_and_names_no_object(pp, broken):
    b, headers, agency_id = owner(pp, "agp-down")
    a, h = admin(pp, "agp-down-root")
    assert put_logo(b, headers, png()).status_code == 200
    keys = logo_keys(pp.store, agency_id)
    if broken == "no store":
        pp.app_state.uploads.store = None
    elif broken == "store down":
        pp.store.fail_with, pp.store.fail_ops = "boom", {"get"}
    elif broken == "object gone":
        pp.store.objects.clear()
    elif broken == "too large":
        for key in keys:
            pp.store.seed_object(key, data=b"x" * (5 * 1024 * 1024 + 1))
    else:
        foreign = f"agency-assets/00000000-0000-0000-0000-000000000000/logo/{'a' * 64}.webp"
        pp.store.seed_object(foreign, data=b"theirs")
        with fixture_db() as conn:
            conn.execute("UPDATE public.agency_profiles SET logo_variants = %s WHERE agency_id = %s",
                         (Jsonb([{"key": foreign, "width": 1, "height": 1, "bytes": 6}]), agency_id))
    for r in (b.get(f"{URL}/logo", headers=AGENCY), a.get(f"{ADMIN_AG}/{agency_id}/logo")):
        assert r.status_code == 503, r.text
        assert r.json() == {"error": "The logo cannot be shown right now. Please try again shortly."}
        assert r.headers["cache-control"] == "no-store" and "agency-assets" not in str(r.headers)


def test_logo_reads_are_limited_per_agency_and_per_administrator(pp):
    b, headers, agency_id = owner(pp, "agp-reads")
    a, h = admin(pp, "agp-reads-root")
    assert put_logo(b, headers, png()).status_code == 200
    assert b.get(f"{URL}/logo", headers=AGENCY).status_code == 200
    with fixture_db() as conn:  # the whole minute's 60 are used
        used = conn.execute("UPDATE public.rate_limits SET request_count = 60, window_start = now() "
                            "WHERE endpoint = 'media:agency-logo' AND ip_address = %s", (f"agency:{agency_id}",))
        assert used.rowcount == 1
    assert b.get(f"{URL}/logo", headers=AGENCY).status_code == 429
    assert b.get(URL, headers=AGENCY).status_code == 200  # the profile itself still answers
    assert a.get(f"{ADMIN_AG}/{agency_id}/logo").status_code == 200  # counted apart
    with fixture_db() as conn:  # and now the administrator's own minute
        for who, count in ((f"user:{admin_id('agp-reads-root')}", 60), (f"agency:{agency_id}", 0)):
            used = conn.execute("UPDATE public.rate_limits SET request_count = %s, window_start = now() "
                                "WHERE endpoint = 'media:agency-logo' AND ip_address = %s", (count, who))
            assert used.rowcount == 1
    assert a.get(f"{ADMIN_AG}/{agency_id}/logo").status_code == 429
    assert a.get(f"{ADMIN_AG}/{agency_id}/profile").status_code == 200
    assert b.get(f"{URL}/logo", headers=AGENCY).status_code == 200


def test_a_suspended_agency_still_reads_its_logo(pp):
    b, headers, agency_id = owner(pp, "agp-paused")
    assert put_logo(b, headers, png()).status_code == 200
    with fixture_db() as conn:
        conn.execute("UPDATE public.agencies SET status = 'suspended' WHERE id = %s", (agency_id,))
    assert get(b)["organization"]["status"] == "suspended"
    assert_logo(b.get(f"{URL}/logo", headers=AGENCY), stored_logo(pp.store, agency_id))


def test_an_administrator_without_a_passkey_sign_in_reads_no_logo_once_enforcement_is_active(pp):
    b, headers, agency_id = owner(pp, "agp-aal")
    a, h = admin(pp, "agp-aal-root")
    assert put_logo(b, headers, png()).status_code == 200
    logo = f"{ADMIN_AG}/{agency_id}/logo"
    assert a.get(logo).status_code == 200
    set_enforcement("active")
    try:
        r = a.get(logo)
        assert r.status_code == 403 and "mfa_required" in r.text
        assert b.get(f"{URL}/logo", headers=AGENCY).status_code == 200  # the agency's own session needs none
    finally:
        set_enforcement("draft")


def test_replacing_a_logo_deletes_the_old_objects_and_the_same_image_keeps_its_own(pp):
    b, headers, agency_id = owner(pp, "agp-swap")
    assert put_logo(b, headers, png((900, 900), (10, 20, 30))).status_code == 200
    first = logo_keys(pp.store, agency_id)
    assert put_logo(b, headers, png((900, 900), (10, 20, 30))).status_code == 200  # the same image again
    assert logo_keys(pp.store, agency_id) == first and not pp.store.deleted  # nothing the live logo needs is deleted
    assert put_logo(b, headers, png((900, 900), (200, 200, 20))).status_code == 200
    second = logo_keys(pp.store, agency_id)
    assert not set(first) & set(second) and set(pp.store.deleted) == set(first)
    assert events_of(agency_id) == [["logo"], ["logo"], ["logo"]]


@pytest.mark.parametrize("data,ctype,statuses", [
    (b"GIF89a....", "image/gif", {415}), (b"<html></html>", "text/html", {415}), (b"x", "application/json", {415}),
    (b"not an image at all", "image/png", {415, 422}), (png()[:200], "image/png", {422}),
    (b"", "image/png", {400}),
    (TIFF, "image/tiff", {415}), (TIFF, "image/png", {415}), (TIFF, "image/jpeg", {415}), (TIFF, "image/webp", {415}),
])
def test_a_bad_logo_is_refused_before_anything_is_stored(pp, data, ctype, statuses):
    b, headers, agency_id = owner(pp, "agp-badlogo")
    assert put_logo(b, headers, data, ctype).status_code in statuses
    assert pp.store.objects == {} and events_of(agency_id) == [] and get(b)["logo"] is None


def test_an_oversized_logo_and_an_unavailable_store_are_refused(pp):
    b, headers, agency_id = owner(pp, "agp-limits")
    assert put_logo(b, headers, b"\0" * (5 * 1024 * 1024 + 1)).status_code == 413
    pp.app_state.uploads.store = None
    assert put_logo(b, headers, png()).status_code == 503
    assert get(b)["logo"] is None  # reading still works without a store


def test_a_failed_store_write_records_nothing_and_leaves_no_object(pp):
    b, headers, agency_id = owner(pp, "agp-fail")
    pp.store.fail_with, pp.store.fail_ops = "boom", {"put"}
    r = put_logo(b, headers, png())
    assert r.status_code == 502 and r.json()["error"] == "The logo could not be stored"
    pp.store.fail_with = None
    assert pp.store.objects == {} and events_of(agency_id) == [] and get(b)["logo"] is None


def test_logo_uploads_are_limited_per_agency_and_day(pp):
    b, headers, agency_id = owner(pp, "agp-rate")
    codes = [put_logo(b, headers, b"not an image", "image/png").status_code for _ in range(10)]
    assert 429 not in codes
    assert put_logo(b, headers, png()).status_code == 429
    assert pp.store.objects == {}


def test_the_database_refuses_a_logo_that_is_not_this_agencys_own_webp(pp):
    b, headers, agency_id = owner(pp, "agp-key")
    acct = account_of(agency_id)
    sha = "a" * 64
    good = {"key": f"agency-assets/{agency_id}/logo/{sha}.webp", "width": 10, "height": 10, "bytes": 100}
    other = {**good, "key": f"agency-assets/00000000-0000-0000-0000-000000000000/logo/{sha}.webp"}
    for bad in ([other], [{**good, "key": good["key"].replace(".webp", ".png")}], [{**good, "width": "x"}], [],
                [good, good, good], {"key": good["key"]}, [{**good, "key": "creator-assets/x"}]):
        with db() as conn:
            assert conn.execute("SELECT o_result FROM public.agency_profile_logo_set(%s, %s)",
                                (acct, Jsonb(bad))).fetchone()[0] == "bad_request", bad
    with db() as conn:
        assert conn.execute("SELECT o_result FROM public.agency_profile_logo_set(%s, %s)",
                            (acct, Jsonb([good]))).fetchone()[0] == "set"
    assert events_of(agency_id) == [["logo"]]


@pytest.mark.parametrize("locked", [True, False])
def test_two_uploads_at_once_never_delete_the_logo_in_use(pp, monkeypatch, locked):
    """A replaces K0 with K1; while A discards K0, B sets K0 again. With the agency's lock B is refused and K1 stays;
    without it (the lock put back to a no-op, the old behaviour) A deletes the live K0 and the logo is gone."""
    import asyncio
    import threading
    from app.agency import profile
    b, headers, agency_id = owner(pp, "agp-race")
    first, second = png((900, 900), (10, 20, 30)), png((900, 900), (200, 200, 20))
    assert put_logo(b, headers, first).status_code == 200
    k0 = logo_keys(pp.store, agency_id)
    other = new_browser(pp)
    login = other.post("/api/v1/agency/auth/login", json={"email": "agp-race" + DOMAIN, "password": PASSWORD},
                       headers=AGENCY)
    assert login.status_code == 200, login.text
    other_headers = {**AGENCY, "x-csrf-token": login.json()["csrf_token"]}
    seen = {}

    class Racing(InMemoryObjectStore):
        async def delete_agency_logo(self, key):
            if key in k0 and "b" not in seen:  # A's discard of the replaced logo has started: B uploads K0 again
                seen["b"] = None

                def b_uploads():
                    seen["b"] = put_logo(other, other_headers, first).status_code
                worker = threading.Thread(target=b_uploads)
                worker.start()
                for _ in range(300):  # the loop stays free, so B's request runs beside A's discard
                    if not worker.is_alive():
                        break
                    await asyncio.sleep(0.05)
            await super().delete_agency_logo(key)

    racing = Racing(public_base=BASE)
    racing.objects.update(pp.store.objects)
    pp.store = pp.app_state.uploads.store = racing
    if not locked:  # a stand-in that takes the parameter and always "gets" the lock
        monkeypatch.setattr(profile, "LOCK_SQL", "SELECT %s::text IS NOT NULL")
    slots = getattr(pp.app_state, "agency_logo_slots", None)
    pp.app_state.agency_logo_slots = asyncio.Semaphore(2)  # the race is between two processes: a slot for each
    try:
        assert put_logo(b, headers, second).status_code == 200
    finally:
        pp.app_state.agency_logo_slots = slots
    with fixture_db() as conn:
        live = [v["key"] for v in conn.execute("SELECT logo_variants FROM public.agency_profiles WHERE agency_id = %s",
                                               (agency_id,)).fetchone()[0]]
    if locked:
        assert seen["b"] == 409  # refused, not queued
        assert live and all(k in racing.objects for k in live) and not set(live) & set(k0)
    else:
        assert seen["b"] == 200 and set(live) == set(k0)
        assert not any(k in racing.objects for k in live)  # the old behaviour: the live logo's object is gone
