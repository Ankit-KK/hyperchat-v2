"""GET /api/v1/public/legal/viewer-terms (L-C, migration 0092) on the scratch database: what the checkout page shows.
Its registry holds the test versions tests.integration.legal_registry publishes; the switch is never on here."""

from tests.integration import db, legal_registry, new_browser, requires_db
from tests.payments.test_stripe_db import stripe  # noqa: F401 - the Stripe app fixture

pytestmark = requires_db
URL = "/api/v1/public/legal/viewer-terms"


def test_the_checkout_page_gets_the_current_terms_and_a_separate_privacy_notice(app):
    legal_registry()
    with db() as conn:
        viewer, privacy = (conn.execute(
            "SELECT version, sha256, public_path FROM public.legal_documents WHERE document_key = %s "
            "ORDER BY effective_at DESC LIMIT 1", (key,)).fetchone() for key in ("viewer_terms", "privacy_policy"))
    r = new_browser(app).get(URL)  # anonymous: no session, no cookie
    assert r.status_code == 200 and r.headers["cache-control"] == "public, max-age=60"
    body = r.json()
    assert body["required"] is False  # the switch is off until the operator turns it on
    assert (body["viewer_terms"]["version"], body["viewer_terms"]["sha256"], body["viewer_terms"]["public_path"]) \
        == viewer
    assert set(body["viewer_terms"]) == {"version", "sha256", "public_path", "effective_at"}
    assert body["privacy_policy"] == {"version": privacy[0], "public_path": privacy[2]}  # a link, no hash to confirm


def test_a_stripe_checkout_records_the_confirmation_on_its_intent(stripe):  # noqa: F811
    """The Stripe path (the fake Stripe client, the real database): the intent keeps the registry row, version, hash
    and the server's time; a checkout without the field (switch off) records nothing; a wrong hash writes nothing."""
    from tests.integration import make_streamer
    from tests.payments.test_stripe_db import P, checkout
    from tests.integration import ORIGIN

    legal_registry()
    make_streamer("authtest-vt-stripe")
    with db() as conn:
        version, digest = conn.execute("SELECT version, sha256 FROM public.legal_documents WHERE document_key = "
                                       "'viewer_terms' ORDER BY effective_at DESC LIMIT 1").fetchone()
    confirmed = checkout(stripe, "authtest-vt-stripe", viewer_terms={"version": version, "sha256": digest})
    plain = checkout(stripe, "authtest-vt-stripe")
    r = stripe.post(f"{P}/authtest-vt-stripe/donations", headers=ORIGIN, json={
        "name": "Ravi", "amount": 100, "gateway": "stripe", "viewer_terms": {"version": version, "sha256": "0" * 64}})
    assert (r.status_code, r.json()["code"]) == (409, "viewer_terms_version_mismatch")
    with db() as conn:
        rows = dict(conn.execute(
            "SELECT d.order_id, (i.viewer_terms_version, i.viewer_terms_sha256, l.document_key, "
            "i.viewer_terms_accepted_at > now() - interval '1 minute')::text FROM public.donations d "
            "JOIN public.donation_intents i ON i.id = d.intent_id "
            "LEFT JOIN public.legal_documents l ON l.id = i.viewer_terms_document_id "
            "WHERE d.order_id IN (%s, %s)", (confirmed["order_id"], plain["order_id"])).fetchall())
    assert rows == {confirmed["order_id"]: f"({version},{digest},viewer_terms,t)", plain["order_id"]: "(,,,)"}
    assert len(stripe.fake_stripe.sessions) == 2  # the refused checkout opened no session
