"""Rule 9 (migration 0091): money is untouched. Two active creators, the same in every way except that one owner holds
every legal record and the other none: the public page, checkout eligibility, a signed webhook payment, its credit, the
PAY-15 accounting evaluation, payout holds and an overlay's OBS session come out the same. (Ledger postings and payout
instructions read none of the 0091 objects either: tests/legal/test_legal_routes.py checks the imports, and
test_no_payment_object_reads_the_legal_tables checks the database functions.)"""

from contextlib import asynccontextmanager

import psycopg

from tests.integration import (
    DOMAIN,
    PG_HOST,
    db,
    legal_registry,
    make_donation,
    make_streamer,
    make_user,
    requires_db,
    target,
    webhook_complete,
)
from tests.realtime.test_realtime_db import obs_token

pytestmark = requires_db
LEGAL_OBJECTS = ("legal_documents", "legal_acceptances", "legal_document_kinds", "legal_status", "legal_record",
                 "legal_activation_block")
ALLOWED_READERS = {"legal_status", "legal_record", "legal_activation_block", "legal_documents_guard",
                   "legal_document_publish", "streamers_legal_activation", "onboarding_activation_block",
                   # L-C (0092): a NEW donation intent's Viewer Interaction Terms confirmation and its switch; no
                   # donation, webhook, accounting, ledger or payout function reads a legal table
                   "donation_intents_viewer_terms_guard", "legal_set_viewer_terms_required"}


def factory(role: str = "hyperchat_app"):
    @asynccontextmanager
    async def connect():
        name, port = target()
        conn = await psycopg.AsyncConnection.connect(f"host={PG_HOST} port={port} dbname={name} user={role}",
                                                     autocommit=True)
        try:
            yield conn
        finally:
            await conn.close()
    return connect


def outcome(app, slug: str, accepted: bool, accounting: bool) -> dict:
    uid = make_user(f"{slug}{DOMAIN}", legal=accepted)
    sid = make_streamer(slug, user_id=uid)
    page = app.get(f"/api/v1/public/streamers/{slug}")
    did = make_donation(sid, 250, payment="pending", moderation="pending", name="Ravi", message="hello")
    paid = webhook_complete(factory(), did, accounting=accounting)
    with db() as conn:
        row = conn.execute(
            "SELECT d.payment_status, d.moderation_status, d.amount_inr, d.credited_inr, "
            "public.creator_donation_block(d.streamer_id), "
            "(SELECT count(*) FROM public.donation_accounting_evaluations e WHERE e.donation_id = d.id), "
            "EXISTS (SELECT 1 FROM public.kyc_payout_hold(%s)) "
            "FROM public.donations d WHERE d.id = %s", (uid, did)).fetchone()
        assert conn.execute("SELECT bool_and(satisfied) FROM public.legal_status(%s, 'creator')",
                            (uid,)).fetchone()[0] is accepted
    overlay = app.get("/api/v1/obs/session", headers={"x-obs-token": obs_token(sid)})
    page_body = {k: v for k, v in page.json().items() if k not in ("slug", "id", "streamer_id", "name")}
    return {"page": (page.status_code, page_body), "paid": (paid.result, paid.payment_status, paid.auto_approved),
            "donation": row, "overlay": overlay.status_code}


def test_money_paths_are_the_same_with_and_without_acceptance(app, accounting_active):
    legal_registry()
    with_records = outcome(app, "authtest-legal-yes", True, accounting=True)
    without = outcome(app, "authtest-legal-no", False, accounting=True)
    assert with_records == without
    assert without["donation"][0] == "success" and without["page"][0] == 200


def test_no_payment_object_reads_the_legal_tables():
    with db("hyperchat_readonly") as conn:
        readers = {name for name, src in conn.execute(
            "SELECT p.proname, p.prosrc FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace")
            if any(obj in src for obj in LEGAL_OBJECTS)}
    assert readers == ALLOWED_READERS
