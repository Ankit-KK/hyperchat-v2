"""Migration 0049 (owner 2026-11-29, "V2 assigns it automatically" and "Yes, alert me"): every creator gets a unique,
case-insensitive, prefix-free order prefix at creation, by every path, and it never changes; each creation records a
creator_created alert with the name, slug and prefix. Synthetic rows only (the env fixture's cleanup removes them)."""

import re

import psycopg
import pytest

from tests.admin.test_admin_api import C, _onboarding
from tests.admin.test_applications import AP, _apply
from tests.integration import db, fixture_db, make_streamer, requires_db

pytestmark = requires_db


def prefix_of(sid: str) -> str:
    with db() as conn:
        return conn.execute("SELECT order_prefix FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0]


def insert(slug: str, prefix: str | None = None, role: str = "hyperchat_app") -> str:
    """A creator row as an API role (or the owner) inserts it; the guard assigns or checks the prefix."""
    conn = fixture_db() if role == "owner" else db(role)
    with conn:
        return conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, order_prefix) VALUES "
                            "(%s, 'P', %s) RETURNING id::text", (slug, prefix)).fetchone()[0]


def alerts(slug: str) -> list[dict]:
    with fixture_db() as conn:
        rows = [r[0] for r in conn.execute("SELECT context FROM public.system_alerts WHERE context->>'kind' = "
                                           "'creator_created' AND context->>'slug' = %s", (slug,)).fetchall()]
        conn.execute("DELETE FROM public.system_alerts WHERE context->>'kind' = 'creator_created' "
                     "AND context->>'slug' = %s", (slug,))
    return rows


def test_a_creator_without_a_prefix_gets_its_slugs_and_variants_stay_unique(app):
    first = insert("authtest-op-alpha")
    assert prefix_of(first) == "authtestop_rp_"  # the slug's a-z/0-9, cut to 10, then _rp_
    second = insert("authtest-op-alpha2")  # same first 10 letters: the first letters plus a number
    third = insert("authtest-op-beta")
    assert prefix_of(second) == "authtesto2_rp_" and prefix_of(third) == "authtesto3_rp_"
    assert insert("authtest-op-x", role="owner")  # every role and path, the owner included
    assert all(len(p) <= 14 for p in map(prefix_of, (first, second, third)))


def legacy(slug: str, prefix: str | None) -> str:
    """A creator row as the cutover ETL loads one (every user trigger off for this one row, as
    etl.rehearsal.prepare_target): any shape, or none. Only the guard off would leave 0027's deferred step-up insert
    trigger pending, and ALTER TABLE refuses to run with pending trigger events."""
    with fixture_db() as conn, conn.transaction():
        conn.execute("ALTER TABLE public.streamers DISABLE TRIGGER USER")
        sid = conn.execute("INSERT INTO public.streamers (streamer_slug, streamer_name, order_prefix) VALUES "
                           "(%s, 'Old', %s) RETURNING id::text", (slug, prefix)).fetchone()[0]
        conn.execute("ALTER TABLE public.streamers ENABLE TRIGGER USER")
    return sid


def test_an_explicit_prefix_wins_but_never_equals_or_overlaps_another(app):
    assert prefix_of(insert("authtest-op-exp", "zq1_rp_")) == "zq1_rp_"  # an explicit value wins over the slug's
    with pytest.raises(psycopg.errors.UniqueViolation):
        insert("authtest-op-clash", "zq1_rp_")
    legacy("authtest-op-upper", "ZQ9_rp_")  # a legacy upper-case value: equal ignoring case still clashes
    with pytest.raises(psycopg.errors.UniqueViolation):
        insert("authtest-op-lower", "zq9_rp_")
    legacy("authtest-op-short", "zq7")  # a legacy value that a new one would start with: an order id matches both
    with pytest.raises(psycopg.errors.UniqueViolation):
        insert("authtest-op-long", "zq7_rp_")
    for bad in ("Bad Prefix", "ZQ2_rp_", "zq2_"):  # a new value must be in the admin format (lower case, _rp_)
        with pytest.raises(psycopg.errors.CheckViolation):
            insert("authtest-op-bad", bad)


def test_assignment_steers_clear_of_a_prefix_related_legacy_value(app):
    """Prefix-free: a candidate that a legacy prefix starts (or that starts one) is skipped for the next variant, so
    "the order id starts with the prefix" matches exactly one creator."""
    legacy("authtest-op-old", "authtestol")  # starts "authtestol_rp_"
    sid = insert("authtest-ol")  # its first candidate "authtestol_rp_" overlaps the legacy prefix
    assert prefix_of(sid) == "authtesto2_rp_"


@pytest.mark.parametrize("role", ["hyperchat_app", "owner"])  # the API role that writes creators, and the owner
def test_a_prefix_never_changes_once_set(app, role):
    sid = insert("authtest-op-fixed")
    before = prefix_of(sid)
    conn = fixture_db() if role == "owner" else db(role)
    with conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
        conn.execute("UPDATE public.streamers SET order_prefix = 'other_rp_' WHERE id = %s", (sid,))
    with fixture_db() as owner, pytest.raises(psycopg.errors.InsufficientPrivilege):
        owner.execute("UPDATE public.streamers SET order_prefix = NULL WHERE id = %s", (sid,))
    assert prefix_of(sid) == before
    with fixture_db() as owner:  # other columns still update
        owner.execute("UPDATE public.streamers SET streamer_name = 'Renamed' WHERE id = %s", (sid,))


def test_the_backfill_gives_a_creator_without_one_its_prefix(app):
    sid = legacy("authtest-op-nopfx", None)
    assert prefix_of(sid) is None
    with fixture_db() as conn:
        assert conn.execute("SELECT public.streamer_assign_order_prefixes()").fetchone()[0] >= 1
    assert prefix_of(sid).endswith("_rp_")
    for role in ("hyperchat_app", "hyperchat_worker"):  # owner-only
        with db(role) as conn, pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("SELECT public.streamer_assign_order_prefixes()")


def test_admin_create_assigns_a_prefix_and_alerts_with_name_slug_and_prefix(app):
    headers = _onboarding(app)
    r = app.post(C, json={"slug": "authtest-op-adm", "name": "Prefix Admin", "razorpay_account": "primary"},
                 headers=headers)
    assert r.status_code == 201, r.text
    created = r.json()["creator"]
    assert created["order_prefix"] == prefix_of(created["id"]) and created["order_prefix"].endswith("_rp_")
    [alert] = alerts("authtest-op-adm")
    assert alert == {"kind": "creator_created", "streamer_id": created["id"], "slug": "authtest-op-adm",
                     "name": "Prefix Admin", "order_prefix": created["order_prefix"]}
    r = app.post(C, json={"slug": "authtest-op-adm2", "name": "N", "razorpay_account": "primary",
                          "order_prefix": created["order_prefix"]}, headers=headers)
    assert (r.status_code, r.json()) == (409, {"error": "That order prefix is already used"})
    assert alerts("authtest-op-adm2") == []  # nothing created, nothing alerted


def test_application_approval_assigns_a_prefix_and_alerts(app):
    headers = _onboarding(app)
    sid = _apply(app, "op-approve")
    r = app.post(f"{AP}/{sid}/approve", json={"slug": "authtest-op-appr", "name": "Approved One"}, headers=headers)
    assert r.status_code == 200, r.text
    creator = r.json()["creator"]
    assert creator["order_prefix"] == prefix_of(creator["id"]) and creator["order_prefix"].endswith("_rp_")
    [alert] = alerts("authtest-op-appr")
    assert (alert["name"], alert["order_prefix"]) == ("Approved One", creator["order_prefix"])


def test_a_short_legacy_prefix_that_blocks_every_variant_falls_back_to_a_hashed_body(app):
    """A legacy "a" overlaps "authtestop_rp_" and every numbered variant ("authtesto2_rp_" ... "authtes999_rp_"): the
    creation still gets a prefix, a hashed body in the same format, instead of looping."""
    legacy("authtest-op-a", "a")
    got = prefix_of(insert("authtest-op-hash"))
    assert re.fullmatch(r"[0-9a-f]{10}_rp_", got) and not got.startswith("a"), got
