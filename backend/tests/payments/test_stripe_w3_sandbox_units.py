"""W3 sandbox (2026-12-06): app.payments.stripe_integrity.parse over bodies Stripe really sent.

The fixtures are genuinely signed test-mode deliveries captured by the Stripe CLI (API version 2026-04-22.dahlia),
scrubbed: object ids are stable W3x placeholders (prefix kept, gate S-1), cardholder fields, URLs and branding
redacted. The signature header is not kept, so these tests parse bodies; they do not verify signatures.
index.json names the sandbox scenario of each body and what the app answered when it received it live.
"""

import json
import re
from pathlib import Path

import pytest

from app.payments import stripe_integrity as si
from app.payments.razorpay import webhook_json

DIR = Path(__file__).parent / "fixtures" / "stripe_w3_sandbox"
FILES = sorted(DIR.glob("[0-9][0-9]-*.json"))
INDEX = json.loads((DIR / "index.json").read_text(encoding="utf-8"))


def load(path: Path):
    raw = path.read_bytes()
    return json.loads(raw), si.parse(webhook_json(raw))


def test_the_corpus_is_present_and_indexed():
    assert len(FILES) >= 50 and set(INDEX) == {f.name for f in FILES}
    types = {json.loads(f.read_bytes())["type"] for f in FILES}
    assert {"refund.created", "refund.updated", "refund.failed", "charge.dispute.created",
            "charge.dispute.funds_withdrawn", "charge.dispute.updated", "charge.dispute.closed",
            "charge.dispute.funds_reinstated"} <= types  # every type 0071 parses, except none never seen


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_each_body_parses_as_its_kind(path):
    event, ev = load(path)
    obj = event["data"]["object"]
    if event["type"] not in si.EVENTS:
        assert ev is None  # completion, expiry, charge.* and payment_intent.* are not reversal evidence
        return
    assert ev is not None and ev.complete, "a genuine Stripe body must parse complete"
    assert (ev.provider_ref, ev.payment_id, ev.charge_id) == (obj["id"], obj["payment_intent"], obj["charge"])
    assert (ev.amount, ev.currency, ev.provider_status) == (obj["amount"], obj["currency"].upper(), obj["status"])
    assert ev.provider_event_at == event["created"]
    if ev.kind == "refund":
        assert ev.status == {"succeeded": "processed", "failed": "failed"}[obj["status"]]
        assert ev.bt_withdrawals is None and ev.respond_by is None
    else:
        assert (ev.phase, ev.status) == si.DISPUTE_STATUS[obj["status"]]
        assert ev.reason_code == obj["reason"] and ev.respond_by == obj["evidence_details"]["due_by"]
        # S-2: an inquiry has no balance transaction; a chargeback one withdrawal; a won one a reinstatement too
        expected = (0, 0) if obj["status"].startswith("warning_") else (1, 1) if obj["status"] == "won" else (1, 0)
        assert (ev.bt_withdrawals, ev.bt_reinstatements) == expected


def test_observed_id_prefixes_match_the_parser():
    """Gate S-1: the prefixes Stripe used in this sandbox are the ones the parser and 0071's CHECKs accept."""
    seen = {}
    for path in FILES:
        obj = json.loads(path.read_bytes())["data"]["object"]
        if obj["object"] in ("refund", "dispute"):
            seen.setdefault(obj["object"], set()).add(obj["id"].split("_")[0])
            assert si.PAYMENT_INTENT.match(obj["payment_intent"]) and si.CHARGE.match(obj["charge"])
    assert seen == {"refund": {"re"}, "dispute": {"du"}}
    for kind, prefixes in seen.items():
        assert all(si._REF[kind].match(p + "_W3x000000000000") for p in prefixes)


def test_a_dispute_balance_transaction_is_in_the_settlement_currency():
    """S-4: the EUR charge's dispute is EUR 5.00 while its balance transaction is in the account's USD."""
    eur = [json.loads(p.read_bytes())["data"]["object"] for p in FILES if "dispute" in p.name]
    eur = [o for o in eur if o["currency"] == "eur" and o["balance_transactions"]]
    assert eur and all(bt["currency"] == "usd" and bt["amount"] < 0 for o in eur for bt in o["balance_transactions"])


def test_nothing_secret_or_identifying_is_committed():
    text = "\n".join(p.read_text(encoding="utf-8") for p in DIR.glob("*.json"))
    assert not re.search(r"\b(sk|rk|pk)_(test|live)_|whsec_|_secret_[A-Za-z0-9]|\bacct_(?!W3x)[A-Za-z0-9]", text)
    assert not re.search(r"(?i)hyperchat\.(space|store)|\"display_name\": \"(?!<REDACTED>)", text)  # domain, branding
    assert '"livemode": true' not in text
    ids = re.findall(r"\b(?:cs_test|acct|evt|pi|ch|re|du|txn|pm|req)_([A-Za-z0-9]{6,})", text)
    assert ids and all(i.startswith("W3x") for i in ids)
