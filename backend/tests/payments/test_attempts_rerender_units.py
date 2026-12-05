"""W1 / migration 0075, coordinator condition 1 (2026-12-05): each re-rendered receive definer differs from the body on
main only by the sibling-attempt rule. The source is the last pinned body (0066 for Razorpay, 0071 for Stripe): its
md5(prosrc) equals the verifier's newest pin before 0075, and the 0075 body's equals the 0075 pin."""

import difflib
import hashlib
import importlib.util
import re
from pathlib import Path

import pytest

from app.payments.verify import HEAD_DELTAS

VERSIONS = Path(__file__).resolve().parents[3] / "database" / "migrations" / "versions"
DUP = "duplicate_intent_capture"
SIBLING = [
    "                    ELSIF public.donation_intent_sibling_paid(r.id) THEN",
    "                        -- 0075 (P-1): another attempt of this donation intent is already paid: nothing is",
    "                        -- credited; the refund alert below queues it for an operator (OD-A3)",
    f"                        v_result := '{DUP}';",
]


def _m0075():
    (path,) = VERSIONS.glob("0075_*.py")
    spec = importlib.util.spec_from_file_location("_m0075r", path)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def prosrc(sql: str) -> str:
    (body,) = re.findall(r"AS \$\$(.*)\$\$", sql, re.S)
    return body


def pin_before(name: str) -> str:
    return [d["pins"][name] for head, d in HEAD_DELTAS.items() if head < "0075" and name in d["pins"]][-1]


@pytest.mark.parametrize("name, before, new, capture", [
    ("razorpay_webhook_receive", "RZP_BEFORE", "RZP_NEW",
     ([], [f"                        OR v_result = '{DUP}');"])),
    ("stripe_webhook_receive", "STRIPE_BEFORE", "STRIPE_NEW",
     (["                    v_capture := v_completion AND v_check IN ('amount_mismatch', 'currency_mismatch', "
       "'payment_mismatch');"],
      ["                    v_capture := v_completion AND (v_check IN ('amount_mismatch', 'currency_mismatch', "
       f"'payment_mismatch') OR v_result = '{DUP}');"])),
])
def test_each_receive_definer_differs_from_mains_body_only_by_the_sibling_rule(name, before, new, capture):
    m = _m0075()
    old_sql, new_sql = getattr(m, before), getattr(m, new)
    assert hashlib.md5(prosrc(old_sql).encode()).hexdigest() == pin_before(name)  # the source is main's body
    assert hashlib.md5(prosrc(new_sql).encode()).hexdigest() == HEAD_DELTAS["0075"]["pins"][name]
    diff = [line for line in difflib.ndiff(old_sql.splitlines(), new_sql.splitlines()) if line[:2] in ("- ", "+ ")]
    removed = [line[2:] for line in diff if line.startswith("- ")]
    added = [line[2:] for line in diff if line.startswith("+ ")]
    if name == "razorpay_webhook_receive":  # the capture line loses its closing ");" to the added OR line
        assert len(removed) == 1 and added[-2] == removed[0][:-2] and removed[0].endswith("));")
        added, removed = [*added[:-2], added[-1]], []
    assert removed == capture[0]
    assert added == SIBLING + capture[1]
