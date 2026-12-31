"""Security events keep what the recovery runbook reads (docs/backup-recovery.md, "After every whole-database restore")
and never carry anything sensitive. Everything is checked on the emitted JSON line, through the real JsonFormatter."""

import ast
import json
import logging
import re
from pathlib import Path
from typing import get_args

import pytest

from app.core.logging import JsonFormatter
from app.routers.agency_transfers import ResolutionIn
from app.security.audit import security_event

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"
DOC = BACKEND.parent / "docs" / "backup-recovery.md"
UUID = "0b9c6a52-3f0e-4d6c-9a51-6f2f5f0c1d2e"
SHA = "ab" * 32
# One realistic value per field name any call passes. A call with a name missing here, or one the logger drops, fails.
SAMPLE = {
    **dict.fromkeys(("user_id", "target_user_id", "previous_user_id", "streamer_id", "signup_id", "invite_id",
                     "agency_id", "agency_account_id", "affiliation_id", "application_id", "case_id", "invitation_id",
                     "invoice_id", "rate_id", "threshold_id", "termination_request_id", "exception_id"), UUID),
    "reason": "for_cause", "status": "active", "path": "/api/v1/x", "method": "POST", "client_ip": "192.0.2.1",
    "streamer_slug": "some-creator", "partner_slug": "some-partner", "account": "primary", "order_id": "order_TEST1",
    "count": 2, "batch_id": 7, "delivery": 1, "rows": 120, "sha256": SHA, "payment_id": "pay_TEST1", "imported": False,
    "action": "invalidate", "decision": "same_person", "provider": "razorpay", "result": "exported",
    "agency_redemption": "needs_admin_review",
    "donation_id": UUID, "card_country": "US", "routed_country": "GB",  # P-2 (0109): the card-country review signal
}
# What each event named in the re-apply table must carry for the operator to repeat the change.
RECOVERY = {
    "user_updated": {"target_user_id", "reason"},
    "soundboard_eligibility_changed": {"streamer_id", "reason"},
    "password_reset_completed": {"user_id"},
    "agency_password_reset_completed": {"agency_account_id"},
    "partner_key_revoked": {"partner_slug"},
    "invite_revoked": {"invite_id"},
    "agency_commission_released": {"agency_id", "count"},
    "agency_affiliation_resolved": {"affiliation_id", "reason"},
    "agency_affiliation_terminated": {"affiliation_id", "reason"},
    "agency_closed": {"agency_id", "reason"},
    # 11.16: reason is the side ("agency" | "creator") or the outcome ("approved" | "refused")
    "agency_termination_requested": {"termination_request_id", "reason"},
    "agency_termination_withdrawn": {"termination_request_id", "reason"},
    "agency_termination_request_decided": {"termination_request_id", "reason"},
    "agency_suspended": {"agency_id", "reason"},
    "agency_classified": {"agency_id", "reason"},
    "agency_invoice_decided": {"invoice_id", "action"},
    "agency_invoice_paid": {"invoice_id"},
    "agency_invoice_payment_voided": {"invoice_id"},
    "agency_invoice_payment_corrected": {"invoice_id"},
    "agency_transfer_cleared": {"invoice_id"},
    "agency_transfer_reported": {"invoice_id", "exception_id"},
    "agency_transfer_decided": {"invoice_id", "exception_id", "action"},
    "agency_invoice_threshold_set": {"agency_id", "threshold_id"},
    "agency_verification_revoked": {"agency_id"},
    "payout_batch_rejected": {"batch_id"},
    "ledger_settlement_imported": {"provider", "sha256", "rows", "batch_id"},
    "ledger_settlement_receipt_recorded": {"provider", "user_id"},
    "ledger_settlement_transfer_recorded": {"user_id"},
    "ledger_creator_fee_rate_set": {"streamer_id", "user_id"},
    "payout_export_delivered": {"batch_id", "sha256", "result", "delivery"},
    "moderator_removed": {"streamer_id"},
    "creator_owner_transferred": {"streamer_id", "previous_user_id", "target_user_id"},
    "creator_status_changed": {"streamer_id", "reason", "status"},
    "creator_classified": {"streamer_id", "reason"},
}


def emitted(event: str, **fields) -> dict:
    """The JSON line the process writes for this event."""
    lines = []
    handler = logging.Handler()
    handler.emit = lambda record: lines.append(JsonFormatter().format(record))
    logger = logging.getLogger("hyperchat.security")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        security_event(event, **fields)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
    [line] = lines
    return json.loads(line)


def _name(call: ast.Call) -> str | None:
    return getattr(call.func, "id", None) or getattr(call.func, "attr", None)


def security_calls() -> list[tuple[str, str | None, set[str]]]:
    """(where, event or None when computed, field names) of every security_event call; names passed through a **kwargs
    parameter are taken from the calls of the function that declares it."""
    found = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
        functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
        for call in (c for c in calls if _name(c) == "security_event"):
            names = {k.arg for k in call.keywords if k.arg} - {"level"}
            for star in (k.value for k in call.keywords if k.arg is None):
                [owner] = [f for f in functions if f.args.kwarg and isinstance(star, ast.Name)
                           and f.args.kwarg.arg == star.id and f.lineno <= call.lineno <= f.end_lineno]
                own = {a.arg for a in (*owner.args.args, *owner.args.kwonlyargs)}
                for user in (c for c in calls if _name(c) == owner.name):
                    assert all(k.arg for k in user.keywords), f"{path.name}:{user.lineno}: a second ** hides the names"
                    names |= {k.arg for k in user.keywords} - own
            first = call.args[0]
            event = first.value if isinstance(first, ast.Constant) else None
            found.append((f"{path.relative_to(APP).as_posix()}:{call.lineno}", event, names))
    return found


CALLS = security_calls()


def test_every_call_passes_only_fields_that_reach_the_log():
    assert len(CALLS) > 150  # the scan really found them
    assert not [p for p in APP.rglob("*.py") if re.search(r"security_event as\b", p.read_text(encoding="utf-8"))]
    lost = [(where, event, name) for where, event, names in CALLS for name in sorted(names)
            if name not in SAMPLE or emitted("probe", **{name: SAMPLE[name]}).get(name) != SAMPLE[name]]
    assert lost == []


def test_every_event_the_recovery_table_names_is_covered():
    section = DOC.read_text(encoding="utf-8").split("### After every whole-database restore", 1)[1]
    section = section.split("**Step-up state.**", 1)[0]
    named = set(re.findall(r"`([a-z_]+)`", section)) & {event for _, event, _ in CALLS}
    assert named == RECOVERY.keys()


@pytest.mark.parametrize("event", sorted(RECOVERY))
def test_a_recovery_event_carries_what_the_runbook_reads(event):
    calls = [(where, names) for where, name, names in CALLS if name == event]
    assert calls
    for where, names in calls:
        line = emitted(event, **{n: SAMPLE[n] for n in names})
        assert line["security_event"] == event and "refused_fields" not in line
        assert {f: line.get(f) for f in RECOVERY[event]} == {f: SAMPLE[f] for f in RECOVERY[event]}, where


SENSITIVE = ("donor@example.invalid", "ABCDE1234F", "HDFC0001234", "123456789012", 123456789012, 9876543210,
             "Asha Kumar", "asha", "a free text note", "eyJhbGciOi.TEST.ONLY", "rzp_live_TESTONLY", "whsec_TESTONLY",
             "pi_TEST1_secret_TESTONLY", "", ["x"], {"a": 1})
CHECKED = ("agency_id", "agency_account_id", "affiliation_id", "application_id", "case_id", "invitation_id",
           "invoice_id", "rate_id", "threshold_id", "termination_request_id", "exception_id", "batch_id", "delivery", "rows", "sha256",
           "payment_id", "imported",
           "action", "decision", "provider", "result", "agency_redemption")


@pytest.mark.parametrize("name", CHECKED)
def test_a_sensitive_value_never_passes_under_an_allowed_name(name):
    for value in (*SENSITIVE, f"{SAMPLE[name]}\n", f"{SAMPLE[name]} donor@example.invalid"):
        line = emitted("probe", user_id=UUID, **{name: value})
        assert name not in line, value
        assert line["refused_fields"] == [name] and line["user_id"] == UUID  # the loss itself is visible, by name only
        assert value in ("", "asha") or str(value) not in json.dumps(line, ensure_ascii=False)


def test_each_decision_the_owner_can_take_on_a_transfer_reaches_the_log():
    """After a restore the log line says which decision to repeat. The names are the route's own."""
    outcomes = get_args(ResolutionIn.model_fields["outcome"].annotation)
    assert len(outcomes) == 2
    assert [emitted("agency_transfer_decided", action=o).get("action") for o in outcomes] == list(outcomes)


def test_numbers_are_numbers_and_unknown_names_are_still_dropped():
    assert "batch_id" not in emitted("probe", batch_id=True) and "imported" not in emitted("probe", imported=1)
    assert "batch_id" not in emitted("probe", batch_id=-1)
    line = emitted("probe", email="donor@example.invalid", note="x", token="TESTONLY", agency_id=None)
    assert line.keys() == {"ts", "level", "logger", "msg", "security_event"}


def test_only_these_events_pass_a_sha256():
    """An invite or reset token is 64 hex characters too, so its shape cannot tell them apart: who passes one can."""
    assert {event for _, event, names in CALLS if "sha256" in names} == {"payout_export_delivered",
                                                                         "ledger_settlement_imported"}
