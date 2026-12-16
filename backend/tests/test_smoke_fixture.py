"""The permanent DEV smoke fixture (tests/e2e/smoke_fixture.py), on a scratch database: the one-time creation and its
dry run, the self-check (clean, and refusing every perturbation), and the isolation each eligibility, listing and
cutover path relies on. Nothing here touches DEV or production; each test uses its own slug and removes it again
(debited through the writer first: the 0031 delete guard is never lifted)."""

import sys
from pathlib import Path

import psycopg
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests" / "e2e"))
import smoke_fixture as sf  # noqa: E402
import smoke_policy as sp  # noqa: E402
from app.public.repository import VISIBLE, PublicRepository  # noqa: E402
from tests.integration import fixture_db, requires_db  # noqa: E402
from tests.jobs.test_jobs_db import factory, run  # noqa: E402

SLUG = "smokefixture-ci"


def _drop(owner, slug=SLUG):
    owner.execute("UPDATE public.users SET streamer_id = NULL WHERE streamer_id IN "
                  "(SELECT id FROM public.streamers WHERE streamer_slug = %s)", (slug,))
    owner.execute("UPDATE public.streamers SET user_id = NULL WHERE streamer_slug = %s", (slug,))
    owner.execute("DELETE FROM public.users WHERE email::text = 'smokefixture-owner@smokeharness.invalid'")
    owner.execute("DELETE FROM public.user_signups WHERE email = 'smokefixture-signup@smokeharness.invalid'")
    owner.execute("UPDATE public.donations SET moderation_status = 'rejected' WHERE order_id LIKE %s", (slug + "-%",))
    owner.execute("DELETE FROM public.jobs WHERE dedupe_key IN (SELECT id::text FROM public.donations "
                  "WHERE order_id LIKE %s)", (slug + "-%",))
    owner.execute("DELETE FROM public.donations WHERE order_id LIKE %s", (slug + "-%",))
    owner.execute("DELETE FROM public.creator_status_events WHERE streamer_id IN "
                  "(SELECT id FROM public.streamers WHERE streamer_slug = %s)", (slug,))
    owner.execute("DELETE FROM public.streamers WHERE streamer_slug = %s", (slug,))


@pytest.fixture
def owner(strict_scratch_db):
    with fixture_db() as conn:
        _drop(conn)
        try:
            yield conn
        finally:
            _drop(conn)


@pytest.fixture
def fixture(owner):
    lines, found = sf.run(owner, apply=True, slug=SLUG)
    assert found == [] and lines[-1] == "COMMITTED", (lines, found)
    return owner, sf.creator_id(owner, SLUG), sf.donation_ids(owner, SLUG)


# ── the one-time script ──────────────────────────────────────────────────────────────────────────────────────────

def test_the_fixture_slug_is_never_a_run_tag_form():
    assert not sp.SUITE_TAG.match(sf.SLUG) and not sp.AUTH_TAG.match(sf.SLUG)
    with pytest.raises(ValueError):
        sp.run_form(sf.SLUG)


@requires_db
def test_the_dry_run_creates_and_checks_everything_then_rolls_back(owner):
    events = owner.execute("SELECT count(*) FROM public.donation_credit_events").fetchone()[0]
    lines, found = sf.run(owner, apply=False, slug=SLUG)
    assert found == [] and lines[-1] == "ROLLED BACK (dry run)", (lines, found)
    assert any("Smoke Supporter 500 INR approved" in x for x in lines) and any("donation_audio job" in x for x in lines)
    assert sf.creator_id(owner, SLUG) is None
    assert owner.execute("SELECT count(*) FROM public.donation_credit_events").fetchone()[0] == events


@requires_db
def test_apply_creates_the_exact_fixture_once_and_is_idempotent(fixture):
    owner, sid, dons = fixture
    assert set(dons) == {sf.SUPPORTER, sf.HIDDEN}
    events = owner.execute("SELECT count(*) FROM public.donation_credit_events WHERE streamer_id = %s",
                           (sid,)).fetchone()[0]
    assert events == 2  # one writer row per credited donation: the normal path, no guard touched
    lines, found = sf.run(owner, apply=True, slug=SLUG)
    assert found == [] and "already present" in lines[0]
    assert owner.execute("SELECT count(*) FROM public.donation_credit_events WHERE streamer_id = %s",
                         (sid,)).fetchone()[0] == events
    assert owner.execute("SELECT status FROM public.jobs WHERE kind = 'donation_audio' AND dedupe_key = %s",
                         (dons[sf.SUPPORTER],)).fetchone()[0] == "queued"


@requires_db
def test_a_partial_fixture_is_refused_never_repaired(fixture):
    owner, sid, dons = fixture
    owner.execute("UPDATE public.donations SET moderation_status = 'rejected' WHERE id = %s", (dons[sf.HIDDEN],))
    owner.execute("DELETE FROM public.donations WHERE id = %s", (dons[sf.HIDDEN],))
    with pytest.raises(sf.Refused, match="without exactly its two fixture donations"):
        sf.run(owner, apply=True, slug=SLUG)


def test_the_cli_refuses_any_database_but_dev(monkeypatch):
    for name in ("hyperchat", "hyperchat_restore_test", "hyperchat_ci"):
        monkeypatch.setenv("HYPERCHAT_SMOKE_DB", f"{name}:5432")
        assert sf.main(["--apply"]) == 2
    assert sf.main(["--bogus"]) == 2


# ── the self-check fails on every perturbation ───────────────────────────────────────────────────────────────────

PERTURB = {
    "message hidden": "UPDATE public.donations SET message_visible = false WHERE id = %(hidden)s",
    "donation rejected": "UPDATE public.donations SET moderation_status = 'rejected' WHERE id = %(hidden)s",
    "goal re-activated later": "UPDATE public.streamers SET goal_activated_at = now() + interval '1 hour' "
                               "WHERE id = %(sid)s",
    "goal off": "UPDATE public.streamers SET goal_is_active = false WHERE id = %(sid)s",
    "an extra donation": "INSERT INTO public.donations (streamer_id, order_id, donor_name, amount, currency, amount_inr, "
                         "payment_status, moderation_status) VALUES (%(sid)s, 'smokefixture-ci-x', 'X', 10, 'INR', 10, "
                         "'success', 'pending')",
    "provider ids": "UPDATE public.donations SET provider_order_id = 'order_x' WHERE id = %(hidden)s",
    "an owner": "WITH u AS (INSERT INTO public.users (email, role) VALUES "
                "('smokefixture-owner@smokeharness.invalid', 'streamer') RETURNING id) "
                "UPDATE public.streamers SET user_id = (SELECT id FROM u) WHERE id = %(sid)s",
    "a linked account": "INSERT INTO public.users (email, role, streamer_id) VALUES "
                        "('smokefixture-owner@smokeharness.invalid', 'streamer', %(sid)s)",
    "an application": "INSERT INTO public.user_signups (name, email, mobile_number, streamer_id, review_status) VALUES "
                      "('Smoke', 'smokefixture-signup@smokeharness.invalid', '+91 99999 00009', %(sid)s, 'approved')",
    "suspended": "UPDATE public.streamers SET status = 'suspended' WHERE id = %(sid)s",
}


REFUSED_BY_DB: dict[str, str] = {}  # case -> the SQLSTATE the database answers (none today: the owner can do all)


@requires_db
@pytest.mark.parametrize("case", sorted(PERTURB))
def test_the_self_check_refuses_a_perturbed_fixture(fixture, case):
    owner, sid, dons = fixture
    assert sf.problems(owner, SLUG) == []
    try:
        owner.execute(PERTURB[case], {"sid": sid, "hidden": dons[sf.HIDDEN]})
    except psycopg.Error as exc:  # only a listed refusal counts; any other error (a typo) fails the test
        assert REFUSED_BY_DB.get(case) == exc.sqlstate, (case, exc.sqlstate, str(exc))
        assert sf.problems(owner, SLUG) == []
        return
    assert case not in REFUSED_BY_DB and sf.problems(owner, SLUG), case


@requires_db
def test_the_self_check_reads_evidence_tables_that_have_no_foreign_key(owner):
    """They keep the creator or donation id without a key (0067, 0073, 0083, 0094, 0098), so a key lookup misses them."""
    found = set(sf.evidence_columns(owner))
    assert {("ledger_entries", "streamer_id"), ("agency_commission_accruals", "streamer_id"),
            ("ledger_fx_provisional", "streamer_id"), ("ledger_fx_settlements", "streamer_id"),
            ("ledger_settlement_matches", "donation_id"), ("ledger_adjustments", "streamer_id"),
            ("ledger_payout_batch_lines", "streamer_id"), ("payout_accounts", "streamer_id"),
            ("kyc_restrictions", "streamer_id"), ("donation_reversals", "donation_id")} <= found, sorted(found)


@requires_db
def test_the_self_check_reports_a_missing_fixture(owner):
    assert "missing" in sf.problems(owner, SLUG)[0]


# ── isolation: payout eligibility ────────────────────────────────────────────────────────────────────────────────

@requires_db
def test_no_role_activates_the_pending_ownerless_fixture(fixture):
    """Every payout build needs an active creator (0075 creator_not_active) and every batch re-check too (0090): an
    pending, ownerless creator is not activated (0091 streamers_legal_activation, SQLSTATE HCL01), not even as the
    schema owner. That role can still write 'suspended' directly, which the self-check refuses (PERTURB)."""
    owner, sid, _ = fixture
    with pytest.raises(psycopg.Error) as exc:
        owner.execute("UPDATE public.streamers SET status = 'active' WHERE id = %s", (sid,))
    assert exc.value.sqlstate == "HCL01"


@requires_db
def test_the_fixture_donations_are_never_posted_to_the_ledger(fixture):
    """Payout candidates come only from ledger rows (0090 ledger_payout_walk_candidates); the posters refuse a donation
    without provider ids (0067 / 0083: out_of_scope), and the pending scan selects none of them."""
    owner, sid, dons = fixture
    for did in dons.values():
        assert owner.execute("SELECT public.ledger_post_donation(%s)", (did,)).fetchone()[0] == "out_of_scope"
    if owner.execute("SELECT to_regprocedure('public.ledger_post_stripe_donation(uuid)')").fetchone()[0]:
        for did in dons.values():
            assert owner.execute("SELECT public.ledger_post_stripe_donation(%s)", (did,)).fetchone()[0] != "posted"
    owner.execute("SELECT public.ledger_post_pending(1000)")
    assert owner.execute("SELECT count(*) FROM public.ledger_entries WHERE streamer_id = %s", (sid,)).fetchone()[0] == 0
    assert sf.problems(owner, SLUG) == []


@requires_db
def test_the_fixture_has_no_payout_account_and_no_owner_to_hold_one(fixture):
    """Batch close excludes a line without an account (0090: account_missing); the account is the OWNER's."""
    owner, sid, _ = fixture
    assert owner.execute("SELECT count(*) FROM public.ledger_payout_account_fingerprint(%s)", (sid,)).fetchone()[0] == 0
    assert owner.execute("SELECT user_id FROM public.streamers WHERE id = %s", (sid,)).fetchone()[0] is None


# ── isolation: public listings ───────────────────────────────────────────────────────────────────────────────────

@requires_db
def test_the_fixture_is_never_listed_or_served_publicly(fixture):
    owner, sid, _ = fixture
    assert owner.execute(f"SELECT count(*) FROM public.streamers WHERE id = %s AND {VISIBLE}", (sid,)).fetchone()[0] == 0
    repo = PublicRepository(factory())
    assert run(repo.active_streamer(SLUG)) is None
    assert SLUG not in [s["slug"] for s in run(repo.active_streamers(100, None, SLUG[:8]))]
