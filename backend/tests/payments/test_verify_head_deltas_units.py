"""P1 of the payment-authenticity plan (verifier 6a-2.10): the head-aware HEAD_DELTAS keys (design P0 §3, tests §8
items 1-8). No head and no migration: the snapshot proves every existing head's expectations, derived baselines and
I10 verdicts are unchanged, and fixture-only heads (9997-0061, never registered) exercise each new key."""

import ast
import hashlib
import importlib.util
import json
import re
from pathlib import Path

import pytest

from app.payments import verify
from app.payments.verify import OWNER, OWNER_ONLY, _delta, _fn, head_expectations, i10_problems
from tests.migrations_once import migration_files
from tests.payments import receipt_standin
from tests.payments import verify_head_snapshot as snapshot
from tests.payments.test_verify_rev7_units import (
    ROLES_SQL, VERSIONS_DIR, FakeConn, FakeCursor, _head_inputs, _privilege_targets, _RecordingOp, _statement_objects,
    acl_value_problems, registry_problems, run, schema_usage_problems,
)
from tests.payments.verify_helpers import ADMIN_READS, SESSION_READS, WEAKER_ADMIN_CHECKS, WEAKER_SESSION_CHECKS, \
    weaken_admin_check, weaken_session_check

FIXTURE = json.loads((Path(__file__).with_name("verify_head_snapshot_0034_0051.json")).read_text(encoding="utf-8"))
SNAPSHOT_HEADS = [f"{i:04d}" for i in range(34, 52)]  # generated from 6a-2.10 (c1e49a9); 0034-0050 = the 6a-2.9 digests
HMAC = "fixture_hmac"  # an existing (unpinned) function, adopted from a fixture head (0052 adopts kyc_hmac_sha256)
# The head the fixture heads 9997-0061 fold onto: 0052, the last head before enforcement (9998 mimics 0053's shape on
# it; the real 0053 and any later head are unregistered for these tests by the `heads` fixture)
LAST = "0052"
HMAC_EXPECT = _fn("p_key bytea, p_msg bytea", "bytea", "sql", ("search_path=pg_catalog",), volatile="i", strict=True)
SECRETS, PAYREC = "fixture_secrets", "fixture_payrecovery"


def after_fields(head: str) -> dict:
    """P1's head_expectations(head), as the snapshot's fields (verify_head_snapshot.before_fields' shape)."""
    return snapshot.before_fields(verify, head)  # the generator's own Expectations reader


def at(head: str, version: int = 170000) -> dict:
    """The pristine catalog of any head (fixture heads included), as captured rows."""
    return snapshot.pristine(snapshot.canonical(after_fields(head)), version)


def found(cat, head, version=170000, admins=frozenset()) -> list:
    return sorted(p for _, _, p, _ in i10_problems(cat, version, admins, head=head)[0])


# ── item 1: the snapshot ──────────────────────────────────────────────────────────────────────────────────────────

def test_the_snapshot_was_generated_before_6a_2_11_and_covers_heads_0034_to_0051():
    assert FIXTURE["verifier_version"] == "6a-2.10" and verify.VERIFIER_VERSION == "6a-3.1"
    assert list(FIXTURE["heads"]) == SNAPSHOT_HEADS == list(FIXTURE["behaviour_heads"])
    assert set(FIXTURE["heads"]) <= set(verify.EXPECTED_HEADS)  # a later head is simply not covered


@pytest.mark.parametrize("head", SNAPSHOT_HEADS)
def test_p1_changes_no_existing_head_expectation_baseline_or_verdict(head):
    """head_expectations(h) and every derived baseline are identical to the pre-6a-2.11 code's (and, for 0034-0050,
    to the pre-P1 code's), and so are the I10
    verdicts on the pristine catalog and on 131 probes (every runtime grant on every scoped table, column, ACL and
    function; each role's login / inherit / presence; each function's SECURITY DEFINER and STRICT; each owner)."""
    snap = snapshot.canonical(after_fields(head))
    assert snap == FIXTURE["snapshots"][FIXTURE["heads"][head]]
    assert snapshot.digest(snap) == FIXTURE["heads"][head]
    assert snapshot.behaviour(i10_problems, snap, head) == FIXTURE["behaviours"][FIXTURE["behaviour_heads"][head]]


FIXTURE_0052 = json.loads((Path(__file__).with_name("verify_head_snapshot_0052.json")).read_text(encoding="utf-8"))


def test_0052_is_0051_plus_exactly_its_delta_and_is_pinned():
    """Head 0052 (payment authenticity P2): its expectations, baselines and verdicts are pinned by the 0052 fixture
    (generated from this verifier), and they differ from 0051's only by what HEAD_DELTAS["0052"] names. The
    parametrized test above keeps every earlier head byte-identical to the pre-6a-2.11 fixture."""
    snap = snapshot.canonical(after_fields("0052"))
    assert list(FIXTURE_0052["heads"]) == ["0052"] and snapshot.digest(snap) == FIXTURE_0052["heads"]["0052"]
    assert snap == FIXTURE_0052["snapshots"][FIXTURE_0052["heads"]["0052"]]
    assert snapshot.behaviour(i10_problems, snap, "0052") == FIXTURE_0052["behaviours"][
        FIXTURE_0052["behaviour_heads"]["0052"]]
    before, d = snapshot.canonical(after_fields("0051")), verify.HEAD_DELTAS["0052"]
    assert set(snap) == set(before) and "roles" not in {k for k in snap if snap[k] != before[k]}  # no new role
    assert set(snap["functions"]) - set(before["functions"]) == set(d["functions"]) | set(d["adopted"])
    assert {k: v for k, v in snap["functions"].items() if k in before["functions"]} == before["functions"]
    assert {k: v for k, v in snap["pins"].items() if k in before["pins"]} == before["pins"]  # no body re-pinned
    assert set(snap["read_relations"]) - set(before["read_relations"]) == set(d["relations"])
    assert snap["no_data_relations"] == ["payment_webhook_secrets"]
    assert found(at("0052"), "0052") == [] and found(at("0052", 150000), "0052", 150000) == []


def test_0052_secrets_are_owner_only_and_the_security_audit_is_readonly_select():
    x = head_expectations("0052")
    for major in (15, 17):
        rows = {(r, g, p) for r, g, p in x.table_acl(major) if r in ("payment_webhook_secrets",
                                                                        "payment_security_events")}
        owner = {(OWNER, p) for p in verify.TABLE_PRIVILEGES[major]}
        assert {(g, p) for r, g, p in rows if r == "payment_webhook_secrets"} == owner  # readonly gets no SELECT
        assert {(g, p) for r, g, p in rows if r == "payment_security_events"} == owner | {
            ("hyperchat_readonly", "SELECT")}
    assert x.fn_acls["razorpay_webhook_signer"] == x.fn_acls["razorpay_integrity_parse"] == {"hyperchat_app"}
    assert x.fn_acls["kyc_hmac_sha256"] == x.fn_acls["payment_webhook_secrets_audit"] == frozenset()
    assert "razorpay_webhook_signer" in x.definers and not {"razorpay_integrity_parse", "kyc_hmac_sha256",
                                                            "payment_webhook_secrets_audit"} & x.definers
    assert x.runtime_rights["payment_webhook_secrets"] == x.runtime_rights["payment_security_events"] == frozenset()
    # unchanged at 0052: donations and the evidence tables (their app INSERT stays until 0053)
    assert x.table_grants.keys() == {"payment_webhook_secrets", "payment_security_events"}
    assert x.runtime_rights["payment_webhook_events"] == {("hyperchat_app", "INSERT")}


FIXTURE_0053 = json.loads((Path(__file__).with_name("verify_head_snapshot_0053.json")).read_text(encoding="utf-8"))


def test_0053_is_0052_plus_exactly_its_delta_and_is_pinned():
    """Head 0053 (payment authenticity P4, enforcement): pinned by the 0053 fixture (generated from this verifier),
    and different from 0052 only by what HEAD_DELTAS["0053"] names. 0052's fixture test above proves 0052 itself is
    byte-identical (schema_usage only enters a snapshot where it differs from the 0007 runtime roles)."""
    snap = snapshot.canonical(after_fields("0053"))
    assert list(FIXTURE_0053["heads"]) == ["0053"] and snapshot.digest(snap) == FIXTURE_0053["heads"]["0053"]
    assert snap == FIXTURE_0053["snapshots"][FIXTURE_0053["heads"]["0053"]]
    assert snapshot.behaviour(i10_problems, snap, "0053") == FIXTURE_0053["behaviours"][
        FIXTURE_0053["behaviour_heads"]["0053"]]
    before, d = snapshot.canonical(after_fields("0052")), verify.HEAD_DELTAS["0053"]
    assert set(snap) - set(before) == {"schema_usage"} and "schema_usage" not in before
    assert snap["schema_usage"] == sorted({*verify.RUNTIME_ROLES, "hyperchat_payrecovery"})
    assert set(snap["functions"]) - set(before["functions"]) == set(d["functions"])
    assert {k: v for k, v in snap["functions"].items() if k in before["functions"]} == before["functions"]
    assert {k: v for k, v in snap["pins"].items() if k in before["pins"]} == before["pins"]  # no body re-pinned
    assert set(snap["read_relations"]) - set(before["read_relations"]) == {"payment_recovery_events"}
    assert set(snap["roles"]) - set(before["roles"]) == {"hyperchat_payrecovery"}
    assert {k: v for k, v in snap["roles"].items() if k in before["roles"]} == before["roles"]
    assert found(at("0053"), "0053") == [] and found(at("0053", 150000), "0053", 150000) == []


def test_0053_revokes_app_evidence_insert_and_scopes_the_recovery_role():
    x, y = head_expectations("0053"), head_expectations("0052")
    for rel in ("payment_webhook_events", "payment_integrity_events"):
        assert y.runtime_rights[rel] == {("hyperchat_app", "INSERT")} and x.runtime_rights[rel] == frozenset()
        assert x.table_grants[rel] == {"hyperchat_app": ("SELECT",), "hyperchat_readonly": ("SELECT",)}
    assert x.table_grants["payment_recovery_events"] == {"hyperchat_readonly": ("SELECT",)}
    assert x.fn_acls["razorpay_webhook_receive"] == {"hyperchat_app"}
    assert x.fn_acls["payment_recover_captured"] == {"hyperchat_payrecovery"}
    assert x.fn_acls["donations_authenticity_guard"] == frozenset()
    assert {"razorpay_webhook_receive", "payment_recover_captured"} <= x.definers
    assert "donations_authenticity_guard" not in x.definers  # keyed on current_user: never a definer
    assert x.triggers["donations", "donations_authenticity_guard"] == (
        "donations_authenticity_guard", "BEFORE", "ROW", frozenset({"INSERT", "UPDATE", "DELETE"}))
    assert "donations_authenticity_guard" < "donations_credit_writer"  # BEFORE ROW triggers fire in name order
    assert x.roles["hyperchat_payrecovery"] == {"login": True, "inherit": False}
    assert "hyperchat_payrecovery" not in verify.RUNTIME_ROLES
    assert y.schema_usage == frozenset(verify.RUNTIME_ROLES)
    assert x.schema_usage == y.schema_usage | {"hyperchat_payrecovery"}


@pytest.mark.parametrize("version", [150000, 170000])
def test_0053_flags_a_missing_recovery_role_its_usage_and_any_edge_or_grant(version):
    cat = at("0053", version)
    cat["schema_acl"] = [r for r in cat["schema_acl"] if r["grantee"] != "hyperchat_payrecovery"]
    assert found(cat, "0053", version) == ["schema_acl_missing:schema_public:hyperchat_payrecovery:USAGE"]
    cat = at("0053", version)
    cat["roles"] = [r for r in cat["roles"] if r["name"] != "hyperchat_payrecovery"]
    assert "role_attribute:missing" in found(cat, "0053", version)
    cat = at("0053", version)  # an edge either way is default-deny
    rec = next(r["oid"] for r in cat["roles"] if r["name"] == "hyperchat_payrecovery")
    app = next(r["oid"] for r in cat["roles"] if r["name"] == "hyperchat_app")
    opt = {"inherit_option": True, "set_option": True} if version >= 160000 else {"inherit_option": None,
                                                                                    "set_option": None}
    cat["members"].append({"member": app, "role": rec, "admin_option": False, **opt})
    assert "role_edge:hyperchat_app->hyperchat_payrecovery" in found(cat, "0053", version)
    cat = at("0053", version)  # the API role may never execute recovery
    cat["function_rights"].append({"role": "hyperchat_app", "name": "payment_recover_captured",
                                   "args": verify.HEAD_DELTAS["0053"]["functions"]["payment_recover_captured"]["args"]})
    assert any(p.startswith("function_acl:payment_recover_captured(") for p in found(cat, "0053", version))


FIXTURE_0054 = json.loads((Path(__file__).with_name("verify_head_snapshot_0054.json")).read_text(encoding="utf-8"))


def test_n12_column_acls_are_head_aware_and_change_no_earlier_head():
    """N12: COLUMN_ACL_BASELINE is folded per head. Every head before 0054 keeps the static 0034 value (none), so the
    0034-0051 and 0052 fixtures above stay byte-identical (canonical() writes column_acl only when a head has one);
    0054 adds exactly its column_acls entries."""
    for h in verify.EXPECTED_HEADS:
        x = head_expectations(h)
        if h < "0054":
            assert x.column_acl == verify.COLUMN_ACL_BASELINE == frozenset(), h
            assert "column_acl" not in snapshot.canonical(after_fields(h)), h
    x, d = head_expectations("0054"), verify.HEAD_DELTAS["0054"]
    assert x.column_acl == {(rel, *e) for rel, es in d["column_acls"].items() for e in es}
    assert {(r, g, p) for r, _, g, p in x.column_acl} == {
        ("realtime_outbox", "hyperchat_app", "UPDATE"), ("realtime_outbox", "hyperchat_worker", "UPDATE"),
        ("jobs", "hyperchat_app", "UPDATE"), ("jobs", "hyperchat_worker", "UPDATE"),
        ("donations", "hyperchat_paymonitor", "SELECT")}
    assert not {c for r, c, _, _ in x.column_acl if r == "donations"} & {"donor_name", "message", "donor_email",
                                                                         "status_token_hash", "amount"}


def test_0054_is_0053_plus_exactly_its_delta_and_is_pinned():
    """Head 0054 (P5): pinned by the 0054 fixture (generated from this verifier); the pristine catalog is clean on
    PG15 and PG17, and the probes' verdicts are the fixture's."""
    snap = snapshot.canonical(after_fields("0054"))
    assert list(FIXTURE_0054["heads"]) == ["0054"] and snapshot.digest(snap) == FIXTURE_0054["heads"]["0054"]
    assert snap == FIXTURE_0054["snapshots"][FIXTURE_0054["heads"]["0054"]]
    assert snapshot.behaviour(i10_problems, snap, "0054") == FIXTURE_0054["behaviours"][
        FIXTURE_0054["behaviour_heads"]["0054"]]
    before, d = snapshot.canonical(after_fields("0053")), verify.HEAD_DELTAS["0054"]
    assert {k: v for k, v in snap["functions"].items() if k in before["functions"]} == before["functions"]
    assert {k: v for k, v in snap["pins"].items() if k in before["pins"]} == before["pins"]  # no body re-pinned
    assert set(snap["functions"]) - set(before["functions"]) == set(d["functions"])
    assert set(snap["no_data_relations"]) - set(before["no_data_relations"]) == set(d["relations"])
    assert set(snap["roles"]) - set(before["roles"]) == {"hyperchat_paymonitor", "hyperchat_alertdelivery"}
    assert found(at("0054"), "0054") == [] and found(at("0054", 150000), "0054", 150000) == []


def test_0054_an_injected_runtime_write_on_the_outbox_jobs_or_alerts_is_drift():
    """A restored INSERT (table level) or an extra column grant on a 0054 relation is flagged (I5 / I6 / §5.4)."""
    for rel in ("realtime_outbox", "jobs", "system_alerts", "payment_monitor_runs"):
        cat = at("0054")
        cat["table_rights"].append({"role": "hyperchat_app", "rel": rel, "priv": "INSERT"})
        assert f"table_insert_granted:hyperchat_app" in found(cat, "0054"), rel
    cat = at("0054")
    cat["column_acl"].append({"rel": "jobs", "col": "payload", "grantee": "hyperchat_app", "privilege": "UPDATE",
                              "grantable": False})
    cat["column_rights"].append({"role": "hyperchat_app", "rel": "jobs", "col": "payload", "priv": "UPDATE"})
    assert found(cat, "0054") == ["column_acl:jobs.payload:hyperchat_app:UPDATE",
                                  "column_update_granted:payload:hyperchat_app"]
    cat = at("0054")
    cat["column_acl"] = [r for r in cat["column_acl"] if (r["rel"], r["col"]) != ("realtime_outbox", "status")]
    assert "column_acl_missing:realtime_outbox.status:hyperchat_app:UPDATE" in found(cat, "0054")


FIXTURE_0055 = json.loads((Path(__file__).with_name("verify_head_snapshot_0055.json")).read_text(encoding="utf-8"))


def test_0055_is_0054_plus_exactly_its_delta_and_is_pinned():
    """Head 0055: the moderation-status audit guard adds exactly one BEFORE UPDATE trigger on donations and its pinned
    function, nothing else; pinned by the 0055 fixture (generated from this verifier)."""
    snap = snapshot.canonical(after_fields("0055"))
    assert list(FIXTURE_0055["heads"]) == ["0055"] and snapshot.digest(snap) == FIXTURE_0055["heads"]["0055"]
    assert snap == FIXTURE_0055["snapshots"][FIXTURE_0055["heads"]["0055"]]
    assert snapshot.behaviour(i10_problems, snap, "0055") == FIXTURE_0055["behaviours"][
        FIXTURE_0055["behaviour_heads"]["0055"]]
    before, d = snapshot.canonical(after_fields("0054")), verify.HEAD_DELTAS["0055"]
    assert {k: v for k, v in snap["functions"].items() if k in before["functions"]} == before["functions"]
    assert {k: v for k, v in snap["pins"].items() if k in before["pins"]} == before["pins"]  # no body re-pinned
    assert set(snap["functions"]) - set(before["functions"]) == set(d["functions"])
    assert set(snap["triggers"]) - set(before["triggers"]) == {"donations.donations_moderation_audit_guard"}
    assert found(at("0055"), "0055") == []


FIXTURE_0056 = json.loads((Path(__file__).with_name("verify_head_snapshot_0056.json")).read_text(encoding="utf-8"))


def test_0056_re_pins_the_receive_definer_and_guard_and_adds_the_order_lookup_guard():
    """Head 0056 (order_lookup redirect): razorpay_webhook_receive and donations_authenticity_guard are re-pinned (new
    bodies), order_lookup_delete_guard is added; pinned by the 0056 fixture (generated from this verifier)."""
    snap = snapshot.canonical(after_fields("0056"))
    assert list(FIXTURE_0056["heads"]) == ["0056"] and snapshot.digest(snap) == FIXTURE_0056["heads"]["0056"]
    assert snap == FIXTURE_0056["snapshots"][FIXTURE_0056["heads"]["0056"]]
    assert snapshot.behaviour(i10_problems, snap, "0056") == FIXTURE_0056["behaviours"][
        FIXTURE_0056["behaviour_heads"]["0056"]]
    before, d = snapshot.canonical(after_fields("0055")), verify.HEAD_DELTAS["0056"]
    assert set(snap["functions"]) - set(before["functions"]) == {"order_lookup_delete_guard"}  # only genuinely new
    for n in ("razorpay_webhook_receive", "donations_authenticity_guard"):  # re-pinned: body changed, pin replaced
        assert snap["pins"][n] == d["pins"][n] and snap["pins"][n] != before["pins"][n]
    assert found(at("0056"), "0056") == []


FIXTURE_0057 = json.loads((Path(__file__).with_name("verify_head_snapshot_0057.json")).read_text(encoding="utf-8"))


def test_0057_re_pins_only_the_receive_definer():
    """Head 0057 (FU-1 / F8): razorpay_webhook_receive is re-pinned (the second-capture refund alert); every other
    expectation is 0056's exactly (the outcome CHECK it widens is outside I10's scope); pinned by the 0057 fixture."""
    snap = snapshot.canonical(after_fields("0057"))
    assert list(FIXTURE_0057["heads"]) == ["0057"] and snapshot.digest(snap) == FIXTURE_0057["heads"]["0057"]
    assert snap == FIXTURE_0057["snapshots"][FIXTURE_0057["heads"]["0057"]]
    assert snapshot.behaviour(i10_problems, snap, "0057") == FIXTURE_0057["behaviours"][
        FIXTURE_0057["behaviour_heads"]["0057"]]
    before, d = snapshot.canonical(after_fields("0056")), verify.HEAD_DELTAS["0057"]
    n = "razorpay_webhook_receive"
    assert snap["pins"][n] == d["pins"][n] != before["pins"][n]
    assert {**snap, "pins": {**snap["pins"], n: before["pins"][n]}} == before  # nothing else moved
    assert found(at("0057"), "0057") == []


FIXTURE_0058 = json.loads((Path(__file__).with_name("verify_head_snapshot_0058.json")).read_text(encoding="utf-8"))


def test_0058_adds_the_stripe_objects_and_changes_no_earlier_head():
    """Head 0058 (Stripe): the owner-only secrets table, its audit trigger, the Stripe signer and receive definers;
    pinned by the 0058 fixture (generated from this verifier). No earlier function, pin, trigger or relation moves,
    and every earlier head's fixture above stays byte-identical."""
    snap = snapshot.canonical(after_fields("0058"))
    assert list(FIXTURE_0058["heads"]) == ["0058"] and snapshot.digest(snap) == FIXTURE_0058["heads"]["0058"]
    assert snap == FIXTURE_0058["snapshots"][FIXTURE_0058["heads"]["0058"]]
    assert snapshot.behaviour(i10_problems, snap, "0058") == FIXTURE_0058["behaviours"][
        FIXTURE_0058["behaviour_heads"]["0058"]]
    before, d = snapshot.canonical(after_fields("0057")), verify.HEAD_DELTAS["0058"]
    assert {k: v for k, v in snap["functions"].items() if k in before["functions"]} == before["functions"]
    assert {k: v for k, v in snap["pins"].items() if k in before["pins"]} == before["pins"]  # no body re-pinned
    assert set(snap["functions"]) - set(before["functions"]) == set(d["functions"])
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        "stripe_webhook_secrets.stripe_webhook_secrets_audit",
        "stripe_webhook_secrets.stripe_webhook_secrets_audit_truncate"}
    assert set(snap["no_data_relations"]) - set(before["no_data_relations"]) == {"stripe_webhook_secrets"}
    assert set(snap["definers"]) - set(before["definers"]) == {"stripe_webhook_signer", "stripe_webhook_receive"}
    assert snap["roles"] == before["roles"]
    assert found(at("0058"), "0058") == []


FIXTURE_0059 = json.loads((Path(__file__).with_name("verify_head_snapshot_0059.json")).read_text(encoding="utf-8"))


def test_0059_drops_the_runtime_delete_and_adds_only_the_order_claim_guard():
    """Head 0059: DELETE on donations is gone from app and worker (the order_lookup cascade bypass), and the order
    claim guard (function, pin, BEFORE INSERT trigger, owner-only EXECUTE) is added; every other expectation is
    0058's exactly; pinned by the 0059 fixture."""
    snap = snapshot.canonical(after_fields("0059"))
    assert list(FIXTURE_0059["heads"]) == ["0059"] and snapshot.digest(snap) == FIXTURE_0059["heads"]["0059"]
    assert snap == FIXTURE_0059["snapshots"][FIXTURE_0059["heads"]["0059"]]
    assert snapshot.behaviour(i10_problems, snap, "0059") == FIXTURE_0059["behaviours"][
        FIXTURE_0059["behaviour_heads"]["0059"]]
    before = snapshot.canonical(after_fields("0058"))
    gone = {("donations", w, "DELETE") for w in ("hyperchat_app", "hyperchat_worker")}
    for major, acl in before["table_acl"].items():
        assert {tuple(e) for e in acl} - {tuple(e) for e in snap["table_acl"][major]} == gone
    g, d = "donations_order_claim_guard", verify.HEAD_DELTAS["0059"]
    assert snap["pins"][g] == d["pins"][g] and g not in before["functions"]
    assert snap["triggers"][f"donations.{g}"] == [g, "BEFORE", "ROW", ["INSERT"]] and snap["fn_acls"][g] == []
    assert g not in snap["definers"]
    rest = {**snap, "table_acl": before["table_acl"],
            **{k: {n: v for n, v in snap[k].items() if n != g} for k in ("functions", "pins", "fn_acls")},
            "triggers": {t: v for t, v in snap["triggers"].items() if t != f"donations.{g}"}}
    assert rest == before  # nothing else moved
    assert found(at("0059"), "0059") == []


FIXTURE_0060 = json.loads((Path(__file__).with_name("verify_head_snapshot_0060.json")).read_text(encoding="utf-8"))


def test_0060_re_pins_only_the_recovery_definer():
    """Head 0060 (T37): payment_recover_captured is re-pinned (its follow-ups through realtime_emit / job_enqueue);
    every other expectation is 0059's exactly; pinned by the 0060 fixture."""
    snap = snapshot.canonical(after_fields("0060"))
    assert list(FIXTURE_0060["heads"]) == ["0060"] and snapshot.digest(snap) == FIXTURE_0060["heads"]["0060"]
    assert snap == FIXTURE_0060["snapshots"][FIXTURE_0060["heads"]["0060"]]
    assert snapshot.behaviour(i10_problems, snap, "0060") == FIXTURE_0060["behaviours"][
        FIXTURE_0060["behaviour_heads"]["0060"]]
    before, d = snapshot.canonical(after_fields("0059")), verify.HEAD_DELTAS["0060"]
    n = "payment_recover_captured"
    assert snap["pins"][n] == d["pins"][n] != before["pins"][n]
    assert {**snap, "pins": {**snap["pins"], n: before["pins"][n]}} == before  # nothing else moved
    assert found(at("0060"), "0060") == []


FIXTURE_0062 = json.loads((Path(__file__).with_name("verify_head_snapshot_0062.json")).read_text(encoding="utf-8"))


def test_agency_applications_head_moves_no_payment_expectation():
    """Head 0062: the agency applications migration adds no payment
    object; its expectations are 0061's exactly; pinned by its fixture."""
    snap = snapshot.canonical(after_fields("0062"))
    assert list(FIXTURE_0062["heads"]) == ["0062"] and snapshot.digest(snap) == FIXTURE_0062["heads"]["0062"]
    assert snap == FIXTURE_0062["snapshots"][FIXTURE_0062["heads"]["0062"]]
    assert snapshot.behaviour(i10_problems, snap, "0062") == FIXTURE_0062["behaviours"][
        FIXTURE_0062["behaviour_heads"]["0062"]]
    assert snap == snapshot.canonical(after_fields("0061"))
    assert found(at("0062"), "0062") == []


FIXTURE_0063 = json.loads((Path(__file__).with_name("verify_head_snapshot_0063.json")).read_text(encoding="utf-8"))


def test_agency_accounts_head_moves_no_payment_expectation():
    """Head 0063: the agency accounts migration adds no payment
    object; its expectations are the agency applications head's exactly; pinned by its fixture."""
    snap = snapshot.canonical(after_fields("0063"))
    assert list(FIXTURE_0063["heads"]) == ["0063"] and snapshot.digest(snap) == FIXTURE_0063["heads"]["0063"]
    assert snap == FIXTURE_0063["snapshots"][FIXTURE_0063["heads"]["0063"]]
    assert snapshot.behaviour(i10_problems, snap, "0063") == FIXTURE_0063["behaviours"][
        FIXTURE_0063["behaviour_heads"]["0063"]]
    assert snap == snapshot.canonical(after_fields("0062"))
    assert found(at("0063"), "0063") == []


FIXTURE_0064 = json.loads((Path(__file__).with_name("verify_head_snapshot_0064.json")).read_text(encoding="utf-8"))


def test_agency_invitations_head_moves_no_payment_expectation():
    """Head 0064: no payment object; its expectations are the
    agency accounts head's exactly; pinned by its fixture."""
    snap = snapshot.canonical(after_fields("0064"))
    assert list(FIXTURE_0064["heads"]) == ["0064"] and snapshot.digest(snap) == FIXTURE_0064["heads"]["0064"]
    assert snap == FIXTURE_0064["snapshots"][FIXTURE_0064["heads"]["0064"]]
    assert snapshot.behaviour(i10_problems, snap, "0064") == FIXTURE_0064["behaviours"][
        FIXTURE_0064["behaviour_heads"]["0064"]]
    assert snap == snapshot.canonical(after_fields("0063"))
    assert found(at("0064"), "0064") == []
FIXTURE_0065 = json.loads((Path(__file__).with_name("verify_head_snapshot_0065.json")).read_text(encoding="utf-8"))


def test_0065_adds_the_rates_role_and_re_pins_only_the_runtime_alert_writer():
    """Head 0065 (F-1, owner F1-1): hyperchat_rates is an application role (LOGIN, NOINHERIT) with USAGE on schema
    public; it holds no pinned function and no scoped table (its alerts are written by owner-only definers, never
    through system_alert_record). system_alert_record is re-pinned (the old fetcher kinds dropped), its signature and
    ACL unchanged. Every other expectation is the previous head's exactly; pinned by the 0065 fixture."""
    snap = snapshot.canonical(after_fields("0065"))
    assert list(FIXTURE_0065["heads"]) == ["0065"] and snapshot.digest(snap) == FIXTURE_0065["heads"]["0065"]
    assert snap == FIXTURE_0065["snapshots"][FIXTURE_0065["heads"]["0065"]]
    assert snapshot.behaviour(i10_problems, snap, "0065") == FIXTURE_0065["behaviours"][
        FIXTURE_0065["behaviour_heads"]["0065"]]
    prev = verify.EXPECTED_HEADS[verify.EXPECTED_HEADS.index("0065") - 1]
    before, d = snapshot.canonical(after_fields(prev)), verify.HEAD_DELTAS["0065"]
    assert d["roles"] == {"hyperchat_rates": {"login": True, "inherit": False}}
    assert d["schema_usage"] == frozenset({"hyperchat_rates"})
    n = "system_alert_record"
    assert set(d["functions"]) == set(d["pins"]) == {n} and d["fn_acls"] == d["table_acls"] == {}
    assert d["functions"][n] == verify.HEAD_DELTAS["0054"]["functions"][n]  # same signature and settings
    assert snap["pins"][n] == d["pins"][n] != before["pins"][n]
    moved = {"roles", "schema_usage", "pins"}
    assert {k: v for k, v in snap.items() if k not in moved} == {k: v for k, v in before.items() if k not in moved}
    assert {**snap["pins"], n: before["pins"][n]} == before["pins"]
    assert found(at("0065"), "0065") == []


FIXTURE_0066 = json.loads((Path(__file__).with_name("verify_head_snapshot_0066.json")).read_text(encoding="utf-8"))


def test_0066_re_pins_the_receive_definer_and_adds_only_the_order_lookup_insert_guard():
    """Head 0066 (Strix, owner go 2026-12-03): razorpay_webhook_receive is re-pinned (a refund or dispute for another
    order is an order_mismatch) and order_lookup_insert_guard (owner-only trigger function, BEFORE INSERT ROW on
    order_lookup) is added. Every other expectation is the previous head's exactly; pinned by the 0066 fixture."""
    snap = snapshot.canonical(after_fields("0066"))
    assert list(FIXTURE_0066["heads"]) == ["0066"] and snapshot.digest(snap) == FIXTURE_0066["heads"]["0066"]
    assert snap == FIXTURE_0066["snapshots"][FIXTURE_0066["heads"]["0066"]]
    assert snapshot.behaviour(i10_problems, snap, "0066") == FIXTURE_0066["behaviours"][
        FIXTURE_0066["behaviour_heads"]["0066"]]
    prev = verify.EXPECTED_HEADS[verify.EXPECTED_HEADS.index("0066") - 1]
    before, d = snapshot.canonical(after_fields(prev)), verify.HEAD_DELTAS["0066"]
    r, g = "razorpay_webhook_receive", "order_lookup_insert_guard"
    assert set(d["pins"]) == set(d["functions"]) == {r, g} and set(d["fn_acls"]) == {g} and d["fn_acls"][g] == frozenset()
    assert d["functions"][r] == verify.HEAD_DELTAS["0057"]["functions"][r]  # same signature and settings
    assert snap["pins"][r] == d["pins"][r] != before["pins"][r] and g not in before["pins"]
    assert snap["triggers"]["order_lookup.order_lookup_insert_guard"] == [g, "BEFORE", "ROW", ["INSERT"]]
    added = {"pins": {r: before["pins"][r]}, "functions": {}, "fn_acls": {}, "triggers": {}}
    back = {k: ({x: v for x, v in snap[k].items() if x not in (g, "order_lookup." + g)} | added.get(k, {}))
            if k in added else v for k, v in snap.items()}
    assert back == before  # nothing else moved
    assert found(at("0066"), "0066") == []


FIXTURE_0069 = json.loads((Path(__file__).with_name("verify_head_snapshot_0069.json")).read_text(encoding="utf-8"))


def test_0069_re_pins_only_the_monitor_alert():
    """Head 0069 (F8, monitor half): payment_monitor_alert is re-pinned (payment-aware suppression), its signature,
    settings and ACL 0054's; every other expectation is the previous head's exactly; pinned by the 0069 fixture."""
    snap = snapshot.canonical(after_fields("0069"))
    assert list(FIXTURE_0069["heads"]) == ["0069"] and snapshot.digest(snap) == FIXTURE_0069["heads"]["0069"]
    assert snap == FIXTURE_0069["snapshots"][FIXTURE_0069["heads"]["0069"]]
    assert snapshot.behaviour(i10_problems, snap, "0069") == FIXTURE_0069["behaviours"][
        FIXTURE_0069["behaviour_heads"]["0069"]]
    prev = verify.EXPECTED_HEADS[verify.EXPECTED_HEADS.index("0069") - 1]
    before, d = snapshot.canonical(after_fields(prev)), verify.HEAD_DELTAS["0069"]
    n = "payment_monitor_alert"
    assert set(d["functions"]) == set(d["pins"]) == {n} and d["fn_acls"] == d["table_acls"] == {}
    assert d["functions"][n] == verify.HEAD_DELTAS["0054"]["functions"][n]  # same signature and settings
    assert snap["pins"][n] == d["pins"][n] != before["pins"][n]
    assert {**snap, "pins": {**snap["pins"], n: before["pins"][n]}} == before  # nothing else moved
    assert found(at("0069"), "0069") == []
FIXTURE_0071 = json.loads((Path(__file__).with_name("verify_head_snapshot_0071.json")).read_text(encoding="utf-8"))


def test_0071_adds_the_stripe_parser_and_re_pins_receive_core_and_revert_only():
    """Head 0071 (Stripe reversals stage A): the new IMMUTABLE stripe_integrity_parse (EXECUTE
    nobody, not a definer); stripe_webhook_receive, donation_accounting_core and payment_accounting_revert re-pinned
    with their signatures, settings and ACLs unchanged. Every other expectation is the previous head's exactly."""
    snap = snapshot.canonical(after_fields("0071"))
    assert list(FIXTURE_0071["heads"]) == ["0071"] and snapshot.digest(snap) == FIXTURE_0071["heads"]["0071"]
    assert snap == FIXTURE_0071["snapshots"][FIXTURE_0071["heads"]["0071"]]
    assert snapshot.behaviour(i10_problems, snap, "0071") == FIXTURE_0071["behaviours"][
        FIXTURE_0071["behaviour_heads"]["0071"]]
    prev = verify.EXPECTED_HEADS[verify.EXPECTED_HEADS.index("0071") - 1]
    before, d = snapshot.canonical(after_fields(prev)), verify.HEAD_DELTAS["0071"]
    new, repinned = "stripe_integrity_parse", {"stripe_webhook_receive", "donation_accounting_core",
                                               "payment_accounting_revert"}
    assert set(d["functions"]) == {new} and set(d["pins"]) == {new} | repinned
    assert d["fn_acls"] == {new: frozenset()} and not d["definers"] and d["table_acls"] == {}
    assert new not in before["functions"] and snap["fn_acls"][new] == []
    for n in repinned:
        assert snap["pins"][n] == d["pins"][n] != before["pins"][n]
        assert snap["functions"][n] == before["functions"][n] and snap["fn_acls"][n] == before["fn_acls"][n]
    rest = {k: v for k, v in snap.items() if k not in ("functions", "pins", "fn_acls")}
    assert rest == {k: v for k, v in before.items() if k not in ("functions", "pins", "fn_acls")}
    assert found(at("0071"), "0071") == []


@pytest.mark.parametrize("role", ("hyperchat_app", "hyperchat_worker"))
def test_a_runtime_delete_on_donations_is_flagged_from_0059_only(role):
    """The donations write rule follows the head's ACL: DELETE was a writer's right through 0058, never from 0059."""
    for head, flagged in (("0058", False), ("0059", True)):
        cat = at(head)
        cat["table_rights"] = [r for r in cat["table_rights"] if not (r["rel"] == "donations" and r["role"] == role
                                                                      and r["priv"] == "DELETE")]
        cat["table_rights"].append({"role": role, "rel": "donations", "priv": "DELETE"})
        assert (f"donations_write:DELETE:{role}" in found(cat, head)) is flagged, head


LEDGER_HEAD = "0067"  # shared ledger L1
FIXTURE_LEDGER = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{LEDGER_HEAD}.json")).read_text(
    encoding="utf-8"))
LEDGER_FNS = ("ledger_entries_append_only", "ledger_creator_rates_guard", "ledger_rule_creator",
              "ledger_rule_tds", "ledger_post_donation", "ledger_post_pending", "ledger_creator_rate_set")
LEDGER_TABLES = ("ledger_entries", "ledger_creator_rates")


def test_the_ledger_head_adds_only_new_objects():
    """Shared ledger L1: two new relations (catalog only), their guard triggers, six functions (two definers for the
    poster only, the two owner-only OD-L1 rule functions, two guards), one role with schema USAGE and no runtime
    right; every expectation of
    the head before it is unchanged (no PAY-15 object, pin, trigger or grant moves); pinned by the ledger fixture."""
    heads = list(verify.HEAD_DELTAS)
    previous = heads[heads.index(LEDGER_HEAD) - 1]  # head-agnostic: whatever merged before the ledger
    snap = snapshot.canonical(after_fields(LEDGER_HEAD))
    assert list(FIXTURE_LEDGER["heads"]) == [LEDGER_HEAD]
    assert snapshot.digest(snap) == FIXTURE_LEDGER["heads"][LEDGER_HEAD]
    assert snap == FIXTURE_LEDGER["snapshots"][FIXTURE_LEDGER["heads"][LEDGER_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, LEDGER_HEAD) == FIXTURE_LEDGER["behaviours"][
        FIXTURE_LEDGER["behaviour_heads"][LEDGER_HEAD]]
    before = snapshot.canonical(after_fields(previous))
    d = verify.HEAD_DELTAS[LEDGER_HEAD]
    assert set(snap["functions"]) - set(before["functions"]) == set(LEDGER_FNS)
    assert {n: snap["pins"][n] for n in LEDGER_FNS} == d["pins"]
    assert set(snap["definers"]) - set(before["definers"]) == {"ledger_post_donation", "ledger_post_pending",
                                                               "ledger_creator_rate_set"}
    assert {n: snap["fn_acls"][n] for n in LEDGER_FNS} == {
        n: (["hyperchat_ledger"] if n.startswith("ledger_post") else ["hyperchat_app"]
            if n == "ledger_creator_rate_set" else []) for n in LEDGER_FNS}
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        *(f"{t}.{t}_append_only{x}" for t in LEDGER_TABLES for x in ("", "_truncate")),
        "ledger_creator_rates.ledger_creator_rates_guard"}
    assert snap["roles"]["hyperchat_ledger"] == {"inherit": False, "login": False}
    assert "hyperchat_ledger" in snap["schema_usage"] and snap["no_data_relations"] == sorted(
        {*before["no_data_relations"], *LEDGER_TABLES})
    for major, acl in snap["table_acl"].items():
        added = {tuple(e) for e in acl} - {tuple(e) for e in before["table_acl"][major]}
        assert {e[0] for e in added} == set(LEDGER_TABLES)
        assert {(g, p) for _, g, p in added if g != "hyperchat_owner"} == {("hyperchat_readonly", "SELECT")}
    rest = {k: v for k, v in snap.items() if k not in ("functions", "pins", "definers", "fn_acls", "triggers",
                                                       "roles", "schema_usage", "no_data_relations", "table_acl",
                                                       "read_relations", "owned_relations", "rights_relations",
                                                       "trigger_relations", "runtime_rights")}
    assert rest == {k: v for k, v in before.items() if k in rest}  # nothing else moved
    for k in ("functions", "pins", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in LEDGER_FNS} == before[k], k
    assert {n: v for n, v in snap["roles"].items() if n != "hyperchat_ledger"} == before["roles"]
    assert found(at(LEDGER_HEAD), LEDGER_HEAD) == []


REVERSALS_HEAD = "0072"  # shared ledger L2 (provisional number)
FIXTURE_REVERSALS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{REVERSALS_HEAD}.json")).read_text(
    encoding="utf-8"))
REVERSAL_FNS = ("ledger_reversal_state", "ledger_holdback_apply", "ledger_carry_forward", "ledger_adjustment_post",
                "ledger_settlement_record")


def test_the_ledger_reversals_head_adds_five_owner_only_functions_and_nothing_else():
    """Shared ledger L2: five new functions, none a definer, none executable by any role; no trigger, relation, role or
    grant, and every expectation of the head before it unchanged; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    previous = heads[heads.index(REVERSALS_HEAD) - 1]
    snap = snapshot.canonical(after_fields(REVERSALS_HEAD))
    assert list(FIXTURE_REVERSALS["heads"]) == [REVERSALS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_REVERSALS["heads"][REVERSALS_HEAD]
    assert snap == FIXTURE_REVERSALS["snapshots"][FIXTURE_REVERSALS["heads"][REVERSALS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, REVERSALS_HEAD) == FIXTURE_REVERSALS["behaviours"][
        FIXTURE_REVERSALS["behaviour_heads"][REVERSALS_HEAD]]
    before = snapshot.canonical(after_fields(previous))
    assert set(snap["functions"]) - set(before["functions"]) == set(REVERSAL_FNS)
    assert {n: snap["pins"][n] for n in REVERSAL_FNS} == verify.HEAD_DELTAS[REVERSALS_HEAD]["pins"]
    assert {n: snap["fn_acls"][n] for n in REVERSAL_FNS} == {n: [] for n in REVERSAL_FNS}
    rest = {k: v for k, v in snap.items() if k not in ("functions", "pins", "fn_acls")}
    assert rest == {k: v for k, v in before.items() if k in rest}  # definers, triggers, relations, roles: unchanged
    for k in ("functions", "pins", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in REVERSAL_FNS} == before[k], k
    assert found(at(REVERSALS_HEAD), REVERSALS_HEAD) == []


# ── fixture heads ─────────────────────────────────────────────────────────────────────────────────────────────────

@pytest.fixture
def heads(monkeypatch):
    """9997: nothing. 9998: one of each new key. 0061: replaces 9998's values (the per-name / per-relation rule)."""
    hmac_pin = "0" * 32
    d97 = _delta("fixture head before the change")
    d98 = _delta(
        "fixture head: every new key",
        definers=frozenset({"payment_accounting_ack_guard"}),
        fn_acls={"donation_accounting_apply": frozenset({"hyperchat_worker"})},
        relations={SECRETS: {"data": False}},
        adopted={HMAC: {"expect": HMAC_EXPECT, "pin": hmac_pin, "acl": frozenset()}},
        table_acls={SECRETS: OWNER_ONLY,
                    "payment_webhook_events": {"hyperchat_app": ("SELECT",), "hyperchat_readonly": ("SELECT",)}},
        runtime_rights={"payment_webhook_events": frozenset(), SECRETS: frozenset()},
        roles={PAYREC: {"login": True, "inherit": False}},
    )
    d99 = _delta(
        "fixture head: replacements",
        fn_acls={"donation_accounting_apply": frozenset({"hyperchat_app", "hyperchat_readonly"})},
        table_acls={"payment_webhook_events": OWNER_ONLY,
                    SECRETS: {"hyperchat_readonly": ("SELECT",)}},
        runtime_rights={SECRETS: frozenset({("hyperchat_app", "INSERT")})},
    )
    for h in reversed([h for h in verify.HEAD_DELTAS if h > LAST]):  # newest first: undone in revision order
        monkeypatch.delitem(verify.HEAD_DELTAS, h)
    for h, d in (("9997", d97), ("9998", d98), ("0061", d99)):
        monkeypatch.setitem(verify.HEAD_DELTAS, h, d)
    verify._check_registry(verify.HEAD_DELTAS)  # the fixture heads are well formed
    return hmac_pin


def with_secrets(cat, version=170000):
    """The catalog with SECRETS created, owner only (an earlier head's pristine catalog has no such relation)."""
    if any(r["rel"] == SECRETS for r in cat["relations"]):
        return cat
    cat["relations"].append({"rel": SECRETS, "kind": "r", "owner": OWNER, "rls": False, "force_rls": False,
                             "policy": False})
    cat["table_acl"] += [{"rel": SECRETS, "grantee": OWNER, "privilege": p, "grantable": False}
                         for p in verify.TABLE_PRIVILEGES[version // 10000]]
    return cat


def with_payrec(cat, **attrs):
    cat["roles"].append({"oid": 16500, "name": PAYREC, "super": False, "inherit": False, "login": True,
                         "createrole": False, "createdb": False, "replication": False, "bypassrls": False, **attrs})
    return cat


# ── item 2: cumulative folding, replace semantics ────────────────────────────────────────────────────────────────

def test_each_new_key_folds_cumulatively_and_replaces_per_name_or_relation(heads):
    x97, x98, x99 = (head_expectations(h) for h in ("9997", "9998", "0061"))
    base = head_expectations(LAST)
    assert snapshot.canonical(after_fields("9997")) == snapshot.canonical(after_fields(LAST))
    assert snapshot.canonical(after_fields("9998"))["no_data_relations"] == sorted(base.no_data | {SECRETS})  # read
    # definers: added from 9998 on, kept at 0061
    assert "payment_accounting_ack_guard" not in x97.definers
    assert x98.definers == x99.definers == base.definers | {"payment_accounting_ack_guard"}
    # fn_acls: replaced (not merged) per name, the others kept
    assert x97.fn_acls["donation_accounting_apply"] == {"hyperchat_app"}
    assert x98.fn_acls["donation_accounting_apply"] == {"hyperchat_worker"}
    assert x99.fn_acls["donation_accounting_apply"] == {"hyperchat_app", "hyperchat_readonly"}
    assert x99.fn_acls["payment_accounting_lock_state"] == base.fn_acls["payment_accounting_lock_state"]
    # relations: every catalog scope from 9998 on; data False = catalog only
    for x in (x98, x99):
        assert SECRETS in x.read_relations and SECRETS in x.owned_relations and SECRETS in x.rights_relations
        assert SECRETS in x.trigger_relations and x.no_data == base.no_data | {SECRETS}
    assert SECRETS not in x97.read_relations + x97.rights_relations + x97.trigger_relations
    assert x97.no_data == base.no_data
    # adopted: expect, pin and ACL from 9998 on
    assert HMAC not in x97.functions and HMAC not in x97.pins and HMAC not in x97.fn_acls
    assert (x98.functions[HMAC], x98.pins[HMAC], x98.fn_acls[HMAC]) == (HMAC_EXPECT, heads, frozenset())
    assert x98.adopted == x99.adopted == base.adopted | {HMAC} == verify.all_heads().adopted
    # table_acls: the relation's entry replaced; OWNER_ONLY = the owner's privileges and nothing else
    owner17 = {(OWNER, p) for p in verify.TABLE_PRIVILEGES[17]}
    rows = lambda x, rel: {(g, p) for r, g, p in x.table_acl(17) if r == rel}  # noqa: E731
    assert rows(x97, "payment_webhook_events") == owner17 | {("hyperchat_app", "SELECT"), ("hyperchat_app", "INSERT"),
                                                             ("hyperchat_readonly", "SELECT")}
    assert rows(x98, "payment_webhook_events") == owner17 | {("hyperchat_app", "SELECT"),
                                                             ("hyperchat_readonly", "SELECT")}
    assert rows(x99, "payment_webhook_events") == owner17
    assert rows(x98, SECRETS) == owner17 and rows(x99, SECRETS) == owner17 | {("hyperchat_readonly", "SELECT")}
    assert rows(x99, "payment_integrity_events") == rows(base, "payment_integrity_events")  # untouched
    assert {(OWNER, p) for p in verify.TABLE_PRIVILEGES[15]} == {(g, p) for r, g, p in x98.table_acl(15)
                                                                 if r == SECRETS}  # no MAINTAIN on PG15
    assert x98.table_acl(16) is None  # an unpinned major stays unpinned
    # runtime_rights: replaced per relation
    assert x97.runtime_rights["payment_webhook_events"] == {("hyperchat_app", "INSERT")}
    assert x98.runtime_rights["payment_webhook_events"] == frozenset() == x98.runtime_rights[SECRETS]
    assert x99.runtime_rights[SECRETS] == {("hyperchat_app", "INSERT")}
    assert x99.runtime_rights["payment_integrity_events"] == {("hyperchat_app", "INSERT")}
    # roles: from 9998 on, with both attributes pinned
    assert PAYREC not in x97.roles and x98.roles[PAYREC] == x99.roles[PAYREC] == {"login": True, "inherit": False}


@pytest.mark.parametrize("bad", [
    {"table_acls": {"payment_webhook_events": {}}},                      # a bare {}: use OWNER_ONLY
    {"table_acls": {"payment_webhook_events": {OWNER: ("SELECT",)}}},   # the owner is implied, never listed
    {"table_acls": {"streamers": OWNER_ONLY}},                           # not a scoped relation
    {"table_acls": {"payment_webhook_events": {"hyperchat_app": ("SELEKT",)}}},
    {"runtime_rights": {"donations": frozenset()}},                      # donations keeps its writer rule
    {"runtime_rights": {"payment_webhook_events": {("hyperchat_app", "INSERT")}}},  # a set, not a frozenset
    {"relations": {"donations": {"data": True}}},                        # already scoped
    {"relations": {"x": {"data": "no"}}},
    {"adopted": {"donation_accounting_apply": {"expect": HMAC_EXPECT, "pin": "0" * 32, "acl": frozenset()}}},
    {"adopted": {HMAC: {"expect": HMAC_EXPECT, "pin": "0" * 32}}},
    {"definers": frozenset({"not_a_pinned_function"})},
    {"fn_acls": {"donation_accounting_apply": {"hyperchat_app"}}},
    {"roles": {"hyperchat_app": {"login": True, "inherit": True}}},     # an existing role
    {"roles": {PAYREC: {"login": True}}},
    {"roles": {PAYREC: {"login": "yes", "inherit": False}}},           # attributes are booleans
])
def test_a_malformed_entry_is_refused(monkeypatch, bad):
    monkeypatch.setitem(verify.HEAD_DELTAS, "0061", _delta("fixture", **bad))
    with pytest.raises(AssertionError):
        verify._check_registry(verify.HEAD_DELTAS)
    with pytest.raises(AssertionError):
        _delta("fixture", unknown_key={})
    monkeypatch.setitem(verify.HEAD_DELTAS, "0061", {**_delta("fixture"), "extra": {}})  # an unknown key
    with pytest.raises(AssertionError):
        verify._check_registry(verify.HEAD_DELTAS)


# ── item 3: the owner-only sentinel is compared ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("version", [150000, 170000])
def test_an_owner_only_relation_is_compared_and_an_injected_runtime_select_is_drift(heads, version):
    cat = with_secrets(at("9998", version), version)
    assert found(cat, "9998", version) == []
    _, unverified = i10_problems(cat, version, head="9998")
    assert not [u for u in unverified if SECRETS in u]  # compared, never "baseline missing"
    cat["table_acl"].append({"rel": SECRETS, "grantee": "hyperchat_app", "privilege": "SELECT", "grantable": False})
    assert found(cat, "9998", version) == [f"table_acl:{SECRETS}:hyperchat_app:SELECT"]
    empty = with_secrets(at("9998", version), version)
    empty["table_acl"] = [r for r in empty["table_acl"] if r["rel"] != SECRETS]  # even an EMPTY catalog ACL
    assert f"table_acl_missing:{SECRETS}:{OWNER}:SELECT" in found(empty, "9998", version)


def test_a_relation_without_any_table_acl_stays_missing_and_unverified(monkeypatch):
    monkeypatch.setitem(verify.HEAD_DELTAS, "0061", _delta("fixture", relations={SECRETS: {"data": False}}))
    cat = with_secrets(at("0061"))
    found_, unverified = i10_problems(cat, 170000, head="0061")
    assert f"table ACL baseline missing for {SECRETS}" in unverified
    assert not [p for _, _, p, _ in found_ if p.startswith("table_acl")]


# ── item 5: data False relations are never read ──────────────────────────────────────────────────────────────────

def test_no_approved_statement_names_a_catalog_only_relation(heads):
    assert verify.all_heads().no_data == head_expectations(LAST).no_data | {SECRETS}
    assert verify.data_queries_naming(verify.all_heads().no_data) == []
    # the check sees a data read: these relations are read by approved data statements
    assert verify.data_queries_naming({"payment_integrity_events", "donations", SECRETS}) == [
        "donations", "payment_integrity_events"]
    assert verify.data_queries_naming({"payment_integrity"}) == []  # whole names only


# ── item 6: adopted and per-function strict ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("version", [150000, 170000])
def test_an_adopted_function_is_pinned_from_its_head_and_body_or_strict_drift_is_flagged(heads, version):
    cat = at("9998", version)
    (row,) = [r for r in cat["functions"] if r["name"] == HMAC]
    assert row["proisstrict"] is True and row["src"] == heads
    assert found(with_secrets(cat, version), "9998", version) == []
    drift = with_secrets(at("9998", version), version)
    for r in drift["functions"]:
        if r["name"] == HMAC:
            r["src"] = "f" * 32
    assert found(drift, "9998", version) == ["body_drift"]
    lax = with_secrets(at("9998", version), version)
    for r in lax["functions"]:
        if r["name"] == HMAC:
            r["proisstrict"] = False
    assert found(lax, "9998", version) == ["function_attr:proisstrict"]
    granted = with_secrets(at("9998", version), version)
    granted["function_acl"].append({"name": HMAC, "args": HMAC_EXPECT["args"], "grantee": "hyperchat_app",
                                    "privilege": "EXECUTE", "grantable": False})
    granted["function_rights"].append({"role": "hyperchat_app", "name": HMAC, "args": HMAC_EXPECT["args"]})
    assert found(granted, "9998", version) == [
        f"function_acl:{HMAC}({HMAC_EXPECT['args']}):hyperchat_app:EXECUTE"]  # rights and ACL: one problem
    # before its head the existing function is out of scope: present, drifted and granted, nothing is flagged
    early = at("9997", version)
    early["functions"] += [r for r in granted["functions"] if r["name"] == HMAC]
    early["function_acl"] += [r for r in granted["function_acl"] if r["name"] == HMAC]
    early["function_rights"] += [r for r in granted["function_rights"] if r["name"] == HMAC]
    assert found(early, "9997", version) == []


def test_strict_is_per_function_and_defaults_to_false():
    assert "strict" not in _fn("", "trigger", "plpgsql", None) and _fn("", "x", "sql", None, strict=True)["strict"]
    # 0052 adopts kyc_hmac_sha256 (0022: STRICT); every other pinned function is non-strict
    assert {n for n, e in head_expectations(LAST).functions.items() if e.get("strict")} == {"kyc_hmac_sha256"}
    assert not any(e.get("strict") for e in head_expectations("0051").functions.values())
    cat = at("0050")
    for r in cat["functions"]:
        if r["name"] == "set_updated_at":
            r["proisstrict"] = True
    assert found(cat, "0050") == ["function_attr:proisstrict"]


def test_definers_from_a_head_flag_a_non_definer(heads):
    cat = with_secrets(at("9998"))
    for r in cat["functions"]:
        if r["name"] == "payment_accounting_ack_guard":
            r["prosecdef"] = False
    assert found(cat, "9998") == ["security"]
    assert found(at("0050"), "0050") == []  # ack_guard is not a definer at 0050 (pristine)


# ── item 7: head-aware relations and roles ───────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("version", [150000, 170000])
def test_a_later_heads_relation_is_expected_absent_earlier_and_missing_from_its_head(heads, version):
    assert found(at("9997", version), "9997", version) == []
    absent = at("9998", version)
    absent["relations"] = [r for r in absent["relations"] if r["rel"] != SECRETS]
    absent["table_acl"] = [r for r in absent["table_acl"] if r["rel"] != SECRETS]
    assert f"ownership:{SECRETS}" in found(absent, "9998", version)
    # present early (as 0054's existing jobs / realtime_outbox will be): its rows are out of the earlier head's scope
    early = with_secrets(at("9997", version), version)
    early["table_rights"].append({"role": "hyperchat_app", "rel": SECRETS, "priv": "INSERT"})
    early["triggers"].append({**at("9997", version)["triggers"][0], "rel": SECRETS, "name": "x"})
    [r.update(owner="postgres") for r in early["relations"] if r["rel"] == SECRETS]
    assert found(early, "9997", version) == []
    # from its head on the same rows are judged: rights, ownership, an unexpected trigger
    late = with_secrets(at("9998", version), version)
    late["table_rights"].append({"role": "hyperchat_app", "rel": SECRETS, "priv": "INSERT"})
    late["triggers"].append({**at("9998", version)["triggers"][0], "rel": SECRETS, "name": "x"})
    [r.update(owner="postgres") for r in late["relations"] if r["rel"] == SECRETS]
    assert found(late, "9998", version) == [f"ownership:{SECRETS}", "table_insert_granted:hyperchat_app",
                                            "unexpected_trigger"]


@pytest.mark.parametrize("head, refused", [("9997", False), ("9998", True)])
def test_load_reads_the_union_and_row_security_refuses_only_within_the_database_heads_scope(
        heads, monkeypatch, head, refused):
    """The catalog read names every head's relations and functions; a later head's relation with a policy (it may
    exist already) refuses nothing before its head, and refuses the whole report from it on (§5.6)."""
    monkeypatch.setattr(verify, "EXPECTED_HEADS", tuple(verify.HEAD_DELTAS))
    conn = FakeConn()
    conn.answers[verify.FIRST][0]["head"] = head
    conn.answers[verify.CAT_RELATIONS] = [*conn.answers[verify.CAT_RELATIONS], {
        "rel": SECRETS, "kind": "r", "owner": OWNER, "rls": True, "force_rls": False, "policy": False}]
    params, execute = {}, FakeCursor.execute

    def recording(self, stmt, p=None):
        if stmt.startswith("DECLARE"):
            params[stmt.split(" FOR ", 1)[1]] = p
        return execute(self, stmt, p)
    monkeypatch.setattr(FakeCursor, "execute", recording)
    r = run(conn)
    assert (r["status"] == "refused" and r["reason"] == f"row_security: {SECRETS}") is refused, r.get("reason")
    if not refused:
        assert r["status"] != "refused", r.get("reason")
        union = verify.all_heads()
        assert params[verify.CAT_TABLE_ACL]["rels"] == list(union.rights_relations) and SECRETS in union.rights_relations
        assert params[verify.CAT_TRIGGERS]["rels"] == [
            *union.trigger_relations, "agency_finance_switches", "agency_invoice_payment_voids",
            "agency_invoice_payments"]  # 0123: in scope for their triggers only
        assert params[verify.CAT_RULES]["rels"] == list(union.read_relations)  # 6a-2.11: the widest scope
        assert params[verify.CAT_FUNCTIONS]["names"] == sorted(union.functions) and HMAC in union.functions
    assert SECRETS in params[verify.CAT_RELATIONS]["rels"]


def test_runtime_rights_replace_the_evidence_rule_from_their_head(heads):
    """9998 takes app INSERT off payment_webhook_events (0053's shape): the 0034 grant is then drift, both as an
    effective right and as an explicit ACL entry; payment_integrity_events keeps the 0034 rule."""
    cat = with_secrets(at("0050"))
    assert [p for p in found(cat, "9998") if "payment_webhook_events" in p or "granted" in p] == [
        "table_acl:payment_webhook_events:hyperchat_app:INSERT", "table_insert_granted:hyperchat_app"]
    cat["column_rights"].append({"role": "hyperchat_app", "rel": "payment_webhook_events", "col": "c",
                                 "priv": "INSERT"})
    assert "column_insert_granted:c:hyperchat_app" in found(cat, "9998")
    assert "column_insert_granted:c:hyperchat_app" not in found(cat, "9997")


@pytest.mark.parametrize("version", [150000, 170000])
def test_an_early_role_is_tolerated_but_checked_and_its_absence_is_flagged_from_its_head(heads, version):
    assert found(with_payrec(at("9997", version)), "9997", version) == []  # present early, holding nothing
    assert found(at("9997", version), "9997", version) == []                 # absent early: expected absent
    assert found(at("9998", version), "9998", version) == []  # from its head: expected, present, clean
    gone = at("9998", version)
    gone["roles"] = [r for r in gone["roles"] if r["name"] != PAYREC]
    assert found(gone, "9998", version) == ["role_attribute:missing"]
    assert found(with_payrec(at("9997", version), super=True), "9997", version) == ["role_attribute:rolsuper"]
    assert found(with_payrec(at("9997", version), login=False), "9997", version) == ["role_attribute:rolcanlogin"]
    assert found(with_payrec(at("9997", version), inherit=True), "9997", version) == ["role_attribute:rolinherit"]
    edge = with_payrec(at("9997", version))
    app_oid = next(r["oid"] for r in edge["roles"] if r["name"] == "hyperchat_app")
    edge["members"].append({"member": 16500, "role": app_oid, "admin_option": False, "inherit_option": False,
                            "set_option": True})
    assert "role_edge:fixture_payrecovery->hyperchat_app" in found(edge, "9997", version)
    granted = with_payrec(at("9997", version))
    granted["table_rights"].append({"role": PAYREC, "rel": "donations", "priv": "UPDATE"})
    assert found(granted, "9997", version) == [f"donations_write:UPDATE:{PAYREC}"]
    # an admin allow-list never makes a registered role trusted, even before its head (C36)
    assert found(granted, "9997", version, admins=frozenset({PAYREC})) == [f"donations_write:UPDATE:{PAYREC}"]


def test_a_registered_roles_login_and_inherit_are_its_own(monkeypatch):
    """A role registered NOLOGIN / INHERIT is judged by its entry, not by the owner-only NOLOGIN rule."""
    monkeypatch.setitem(verify.HEAD_DELTAS, "0061", _delta("fixture", roles={PAYREC: {"login": False,
                                                                                         "inherit": True}}))
    cat = at("0061")
    assert [r for r in cat["roles"] if r["name"] == PAYREC][0]["login"] is False and found(cat, "0061") == []
    for attr, code in (("login", "role_attribute:rolcanlogin"), ("inherit", "role_attribute:rolinherit")):
        flipped = at("0061")
        [r.update({attr: not r[attr]}) for r in flipped["roles"] if r["name"] == PAYREC]
        assert found(flipped, "0061") == [code]


def test_a_column_acl_on_a_newly_scoped_relation_is_compared_from_its_head(heads):
    cat = with_secrets(at("9998"))
    cat["column_acl"].append({"rel": SECRETS, "col": "secret", "grantee": "hyperchat_app", "privilege": "SELECT",
                              "grantable": False})
    assert found(cat, "9998") == [f"column_acl:{SECRETS}.secret:hyperchat_app:SELECT"]
    early = with_secrets(at("9997"))
    early["column_acl"] = cat["column_acl"]
    assert found(early, "9997") == []  # before its head the relation is out of scope


def test_a_marker_cannot_hide_a_new_key(monkeypatch):
    """The registry's "empty" rule counts the new keys: a no_payment_delta marker with any of them fails."""
    from tests.payments import test_verify_rev7_units as rev7
    rev7.test_every_migration_from_0034_is_a_registered_head_in_order()
    for key, value in (("roles", {PAYREC: {"login": True, "inherit": False}}), ("definers", frozenset({HMAC})),
                       ("runtime_rights", {"payment_webhook_events": frozenset()})):
        monkeypatch.setitem(verify.HEAD_DELTAS, "0061", {**verify.no_payment_delta("fixture"), key: value})
        with pytest.raises(AssertionError):
            rev7.test_every_migration_from_0034_is_a_registered_head_in_order()


# ── item 8: N11 ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_n11_the_dead_expected_triggers_constant_is_gone():
    assert not hasattr(verify, "EXPECTED_TRIGGERS")


# ── item 4: the text registry refuses unregistered ACL, definer and role changes (mutation fixtures) ──────────────

def _registry(head, extra=(), delta=None, roles_sql=None):
    statements, text = _head_inputs(head)
    statements = [*statements, *extra]
    return registry_problems(head, statements, text + "\n".join(extra), delta or verify.HEAD_DELTAS[head],
                             roles_sql if roles_sql is not None else ROLES_SQL.read_text(encoding="utf-8"))


@pytest.mark.parametrize("sql, problem", [
    ("REVOKE INSERT ON public.payment_webhook_events FROM hyperchat_app", "table_acl_unregistered:payment_webhook_events"),
    ("GRANT SELECT ON TABLE public.donation_reversals, public.streamers TO hyperchat_auth",
     "table_acl_unregistered:donation_reversals"),
    ("grant update on donations to hyperchat_readonly", "table_acl_unregistered:donations"),
    ("DO $$ BEGIN EXECUTE 'GRANT DELETE ON public.payment_integrity_events TO hyperchat_worker'; END $$",
     "table_acl_unregistered:payment_integrity_events"),
    ("GRANT EXECUTE ON FUNCTION public.exchange_rates_record(date), public.donation_accounting_apply(uuid) "
     "TO hyperchat_worker", "fn_acl_unregistered:donation_accounting_apply"),
    ("REVOKE ALL ON FUNCTION public.payment_accounting_lock_state() FROM hyperchat_app",
     "fn_acl_unregistered:payment_accounting_lock_state"),
    ("CREATE ROLE hyperchat_payrecovery LOGIN", "refused:CREATE ROLE"),
    ("ALTER ROLE hyperchat_app SUPERUSER", "refused:ALTER ROLE"),
    ("GRANT hyperchat_owner TO hyperchat_app", "refused:GRANT HYPERCHAT_OWNER TO HYPERCHAT_APP"),
    ("GRANT SELECT ON ALL TABLES IN SCHEMA public TO hyperchat_auth",
     "refused:GRANT SELECT ON ALL TABLES IN SCHEMA PUBLIC TO HYPERCHAT_AUTH"),
    ("ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT INSERT ON TABLES TO hyperchat_app",
     "refused:ALTER DEFAULT PRIVILEGES"),
    ("REVOKE ALL ON FUNCTION public.donation_accounting_apply FROM hyperchat_app",  # no argument list
     "fn_acl_unregistered:donation_accounting_apply"),
    ('REVOKE INSERT ON public."payment_webhook_events" FROM hyperchat_app',  # a quoted identifier
     "table_acl_unregistered:payment_webhook_events"),
    ("DO $$ BEGIN EXECUTE format('REVOKE INSERT ON public.%I FROM hyperchat_app', 'payment_webhook_events'); "
     "END $$", "refused:REVOKE INSERT ON public.%I FROM hyperchat_app', 'payment_webhook_events');"),
    ("DO $$ BEGIN EXECUTE format('REVOKE ALL ON FUNCTION public.%I() FROM hyperchat_app', 'x'); END $$",
     "refused:REVOKE ALL ON FUNCTION public.%I() FROM hyperchat_app', 'x');"),  # a dynamic function target
    ("-- the owner's note\nrevoke insert on public.payment_integrity_events from hyperchat_app -- it's gone",
     "table_acl_unregistered:payment_integrity_events"),  # an apostrophe in a comment hides nothing
])
def test_an_unregistered_privilege_or_role_change_fails_the_registry(sql, problem):
    assert _registry("0050") == []
    assert problem in _registry("0050", [sql]), _registry("0050", [sql])


def test_out_of_scope_grants_and_prose_do_not_fail_the_registry():
    for sql in ("GRANT SELECT ON public.exchange_rates TO hyperchat_app",
                "GRANT USAGE ON SEQUENCE public.exchange_rates_id_seq TO hyperchat_app",
                "CREATE FUNCTION public.f() RETURNS void LANGUAGE plpgsql AS $$ BEGIN RAISE 'revoke it instead'; "
                "END $$",
                "ALTER TABLE public.streamers ADD CONSTRAINT c CHECK (action IN ('grant', 'revoke'))"):
        assert _registry("0050", [sql]) == [], sql
    rels, fns, refused = _privilege_targets(["GRANT SELECT ON public.a, b TO x; REVOKE ALL ON FUNCTION public.f(int),"
                                             " g() FROM y"])
    assert (rels, fns, refused) == ({"a", "b"}, {"f", "g"}, [])


def test_the_0035_revokes_need_their_fn_acls_entries():
    delta = {**verify.HEAD_DELTAS["0035"], "fn_acls": {}}
    assert _registry("0035", delta=delta) == ["fn_acl_unregistered:payment_accounting_ack_guard",
                                              "fn_acl_unregistered:payment_accounting_scope_covers"]


def test_a_security_definer_must_match_the_definer_set():
    definer = ("CREATE OR REPLACE FUNCTION public.payment_accounting_ack_guard() RETURNS trigger LANGUAGE plpgsql "
               "SECURITY DEFINER SET search_path = pg_catalog, public AS $$ BEGIN RETURN NEW; END $$")
    delta = verify.HEAD_DELTAS["0035"]
    stmts, text = _head_inputs("0035")
    stmts = [s for s in stmts if "FUNCTION public.payment_accounting_ack_guard()" not in s or "$$" not in s]
    got = registry_problems("0035", [*stmts, definer], text, delta, ROLES_SQL.read_text(encoding="utf-8"))
    assert "definer:payment_accounting_ack_guard" in got
    # a re-created 0034 definer without SECURITY DEFINER is flagged too
    lost = [s.replace("SECURITY DEFINER", "") if "FUNCTION public.payment_accounting_keep(" in s else s
            for s in _head_inputs("0035")[0]]
    assert "definer:payment_accounting_keep" in registry_problems("0035", lost, text, delta, "")


def test_registered_roles_must_be_in_roles_sql_and_adopted_pins_must_match_their_defining_migration(monkeypatch):
    delta = _delta("fixture", roles={PAYREC: {"login": True, "inherit": False}})
    assert "role_not_in_roles_sql:" + PAYREC in _registry("0050", delta=delta)
    assert _registry("0050", delta=delta, roles_sql=f"('{PAYREC}', true)") == []
    real = "kyc_hmac_sha256"  # only to read its 0022 md5 through the test helper (as of 0050: not yet adopted)
    md5 = __import__("tests.payments.test_verify_rev7_units", fromlist=["_"])._defining_md5(real, "0050")
    assert md5 is not None and real not in head_expectations("0050").functions
    assert verify.HEAD_DELTAS["0052"]["adopted"][real]["pin"] == md5  # the real adoption pins the same body
    good = _delta("fixture", adopted={real: {"expect": HMAC_EXPECT, "pin": md5, "acl": frozenset()}})
    bad = _delta("fixture", adopted={real: {"expect": HMAC_EXPECT, "pin": "0" * 32, "acl": frozenset()}})
    assert _registry("0050", delta=good) == [] and _registry("0050", delta=bad) == [f"adopted_pin:{real}"]
    # an adopted function is never created in its adopting migration (that is a functions + pins entry)
    created = "CREATE OR REPLACE FUNCTION public.kyc_hmac_sha256(bytea, bytea) RETURNS bytea LANGUAGE sql AS $$ x $$"
    assert f"adopted_created_here:{real}" in _registry("0050", [created], delta=good)


# ── 6a-2.11: rewrite rules (run-7) and the pinned search_path (run-6 NV6-4) ─────────────────────────────────────

def _rule(rel, name, event="3", kind="r"):
    return {"rel": rel, "kind": kind, "name": name, "event": event}  # CAT_RULES' row (ev_type '1' = SELECT)


@pytest.mark.parametrize("version", [150000, 170000])
@pytest.mark.parametrize("row, problem", [
    (_rule("donations", "redirect"), "unexpected_rule:donations:redirect"),  # an INSERT rule on donations
    (_rule("payment_integrity_events", "drop_it", "2"), "unexpected_rule:payment_integrity_events:drop_it"),
    (_rule("payment_accounting_state", "_RETURN", "1"), "unexpected_rule:payment_accounting_state:_RETURN"),  # a table
    (_rule("payment_integrity_current", "_RETURN", "3", "v"), "unexpected_rule:payment_integrity_current:_RETURN"),
    (_rule("payment_integrity_current", "shadow", "1", "v"), "unexpected_rule:payment_integrity_current:shadow"),
    (_rule("streamers", "_return", "1", "v"), "unexpected_rule:streamers:_return"),  # the name is exact
])
def test_every_rule_on_a_scoped_relation_is_unexpected_but_a_views_own_select_rule(row, problem, version):
    cat = at("0051", version)
    assert found(cat, "0051", version) == []
    cat["rules"] += [_rule("payment_integrity_current", "_RETURN", "1", "v"), _rule("x_mv", "_RETURN", "1", "m"), row]
    assert found(cat, "0051", version) == [problem]
    (got,) = [f for f in i10_problems(cat, version, head="0051")[0] if f[2] == problem]
    assert got[:2] == ("rule", f"{row['rel']}.{row['name']}")


# ── 6a-2.12: each watched relation's kind (run-7) ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("version", [150000, 170000])
@pytest.mark.parametrize("rel", ["donations", "alembic_version", "payment_integrity_current"])
@pytest.mark.parametrize("kind", ["v", "m", "p", "f", "r"])
def test_a_watched_relation_of_another_kind_is_structural(rel, kind, version):
    """A same-named view, matview, partitioned or foreign table owned by the owner passes ownership and the rules
    check; only its kind differs. Every watched relation is a plain table but the 0029 view."""
    cat = at("0051", version)
    assert found(cat, "0051", version) == []
    expected = "v" if rel == "payment_integrity_current" else "r"
    (row,) = [r for r in cat["relations"] if r["rel"] == rel]
    assert row["kind"] == expected and verify.RELATION_KINDS.get(rel, "r") == expected
    row["kind"] = kind
    got = [f for f in i10_problems(cat, version, head="0051")[0]]
    if kind == expected:
        assert got == []
        return
    assert [p for _, _, p, _ in got] == [f"relation_kind:{rel}"]
    assert got[0][:2] == ("relation", rel) and got[0][3]["relkind"] == kind


def test_a_relation_kind_is_checked_at_every_registered_head():
    for head in verify.EXPECTED_HEADS:
        cat = at(head)
        for r in cat["relations"]:
            r["kind"] = "v" if r["kind"] == "r" else "r"
        assert found(cat, head) == sorted(f"relation_kind:{r}" for r in head_expectations(head).read_relations), head


def test_a_rule_is_a_catalog_row_every_catalog_must_carry():
    cat = at("0051")
    del cat["rules"]
    with pytest.raises(KeyError):  # fail closed: a catalog without the rules read is never judged clean
        i10_problems(cat, 170000, head="0051")


def test_a_rule_on_a_later_heads_relation_is_out_of_scope_until_its_head(heads):
    early = with_secrets(at("9997"))
    early["rules"].append(_rule(SECRETS, "r1"))
    assert found(early, "9997") == []
    late = with_secrets(at("9998"))
    late["rules"].append(_rule(SECRETS, "r1"))
    assert found(late, "9998") == [f"unexpected_rule:{SECRETS}:r1"]


def test_a_scripted_run_reports_a_rule_as_structural_i10():
    conn = FakeConn(answers={verify.CAT_RULES: [_rule("donation_reversals", "reroute")]})
    r = run(conn)
    hits = [f for f in r["findings"] if f["invariant"] == "I10" and f["class"] == "structural"
            and f["detail"].get("problem") == "unexpected_rule:donation_reversals:reroute"]
    assert len(hits) == 1 and hits[0]["entity_kind"] == "rule", r["findings"]
    assert verify.CAT_RULES in verify._APPROVED_SQL and "pg_catalog.pg_rewrite" in verify.CAT_RULES


def test_the_search_path_is_pinned_first_in_the_transaction():
    """NV6-4: the first statement after BEGIN pins search_path to pg_catalog, pg_temp, before any SET or data read,
    so an inherited path (a role or connection setting, public first) never resolves a verifier function or
    operator."""
    conn = FakeConn()
    run(conn)
    assert conn.log[:2] == ["BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY",
                            "SET LOCAL search_path = pg_catalog, pg_temp"]
    assert conn.log.count("SET LOCAL search_path = pg_catalog, pg_temp") == 1
    assert not [x for x in conn.log if "search_path" in x and x != conn.log[1]]
    for other in ("SET LOCAL search_path = public, pg_catalog", "SET LOCAL search_path = pg_catalog",
                  "SET search_path = pg_catalog, pg_temp", "SET LOCAL search_path = pg_catalog, pg_temp; RESET ALL"):
        assert not verify.statement_allowed(other), other


def test_every_approved_statement_names_its_relations_schema_qualified():
    """Under search_path = pg_catalog, pg_temp a bare public name would not resolve (a refused run) and a bare
    catalog name could only be pg_catalog's: every FROM / JOIN target is public.x or pg_catalog.x, a CTE of the same
    statement, or a set-returning function; no statement casts to regclass or calls a public function."""
    import re
    for sql in verify._APPROVED_SQL:
        ctes = set(re.findall(r"(?:\bWITH|,)\s+(\w+)\s+AS\s+\(", sql))
        for m in re.finditer(r"\b(?:FROM|JOIN)\s+(?!LATERAL\b)([\w.]+)(\s*\()?", sql):
            name, call = m.group(1), m.group(2)
            if call:  # unnest(...), aclexplode(...), jsonb_to_recordset(...): pg_catalog functions
                assert "." not in name or name.startswith("pg_catalog."), (name, sql)
                continue
            assert name.startswith(("public.", "pg_catalog.")) or name in ctes, (name, sql)
        assert "regclass" not in sql and not re.search(r"\bpublic\.\w+\s*\(", sql), sql


# ── 6a-2.11: a registry ACL value must be what the migration's GRANT / REVOKE text makes of the previous value ────

PWE, APPLY = "payment_webhook_events", "donation_accounting_apply"
PWE_0034 = {"hyperchat_app": ("SELECT", "INSERT"), "hyperchat_readonly": ("SELECT",)}  # _TABLE_GRANTS
EVERY_RUNTIME = ", ".join((*verify.RUNTIME_ROLES, "PUBLIC"))


def _with(**keys):
    return _delta("fixture", **keys)


@pytest.mark.parametrize("sql, entry, problem", [
    # an entry wider than the GRANT
    (f"GRANT SELECT ON public.{PWE} TO hyperchat_auth",
     {**PWE_0034, "hyperchat_auth": ("SELECT", "INSERT")}, f"table_acl_value:{PWE}"),
    # an entry missing a privilege the GRANT gives
    (f"GRANT SELECT, UPDATE ON TABLE public.{PWE} TO hyperchat_auth",
     {**PWE_0034, "hyperchat_auth": ("SELECT",)}, f"table_acl_value:{PWE}"),
    # a REVOKE not reflected in the entry
    (f"REVOKE INSERT ON public.{PWE} FROM hyperchat_app", PWE_0034, f"table_acl_value:{PWE}"),
    (f"revoke all privileges on {PWE} from hyperchat_readonly", PWE_0034, f"table_acl_value:{PWE}"),
])
def test_a_table_acls_value_that_differs_from_the_grant_text_fails_the_registry(sql, entry, problem):
    assert _registry("0050", [sql], delta=_with(table_acls={PWE: entry})) == [problem]


@pytest.mark.parametrize("sql, entry", [
    (f"GRANT SELECT ON public.{PWE} TO hyperchat_auth", {**PWE_0034, "hyperchat_auth": ("SELECT",)}),
    (f"GRANT SELECT, UPDATE ON TABLE public.{PWE} TO hyperchat_auth",
     {**PWE_0034, "hyperchat_auth": ("SELECT", "UPDATE")}),
    (f"REVOKE INSERT ON public.{PWE} FROM hyperchat_app", {**PWE_0034, "hyperchat_app": ("SELECT",)}),
    (f"REVOKE ALL ON public.{PWE} FROM hyperchat_app, hyperchat_readonly CASCADE", verify.OWNER_ONLY),
    (f"GRANT DELETE ON public.{PWE} TO hyperchat_worker; REVOKE DELETE ON public.{PWE} FROM hyperchat_worker",
     PWE_0034),  # statement order: the later REVOKE wins
    (f"REVOKE INSERT ON public.{PWE} FROM hyperchat_app; GRANT INSERT ON public.{PWE} TO GROUP hyperchat_app",
     PWE_0034),  # and the later GRANT
    (f"GRANT SELECT ON public.{PWE} TO hyperchat_readonly", PWE_0034),  # already held: unchanged
])
def test_a_table_acls_value_equal_to_the_grant_text_passes(sql, entry):
    assert _registry("0050", [sql], delta=_with(table_acls={PWE: entry})) == []


def test_a_value_changed_without_any_statement_fails_and_one_kept_needs_no_statement():
    assert _registry("0050", delta=_with(table_acls={PWE: {"hyperchat_app": ("SELECT",)}})) == [
        f"table_acl_value:{PWE}"]
    assert _registry("0050", delta=_with(table_acls={PWE: PWE_0034})) == []  # an entry that keeps the value
    assert _registry("0050", delta=_with(fn_acls={APPLY: frozenset({"hyperchat_worker"})})) == [
        f"function_acl_value:{APPLY}"]


@pytest.mark.parametrize("sql, entry, problem", [
    (f"GRANT EXECUTE ON FUNCTION public.{APPLY}(uuid) TO hyperchat_worker", {"hyperchat_app"},
     f"function_acl_value:{APPLY}"),  # missing the grant
    (f"GRANT EXECUTE ON FUNCTION public.{APPLY}(uuid) TO hyperchat_worker",
     {"hyperchat_app", "hyperchat_worker", "PUBLIC"}, f"function_acl_value:{APPLY}"),  # wider
    (f"REVOKE ALL ON FUNCTION public.{APPLY}(uuid) FROM hyperchat_app", {"hyperchat_app"},
     f"function_acl_value:{APPLY}"),  # the REVOKE not reflected
    (f"GRANT EXECUTE ON FUNCTION public.{APPLY}(uuid) TO hyperchat_worker", {"hyperchat_app", "hyperchat_worker"},
     None),
    (f"REVOKE EXECUTE ON FUNCTION public.{APPLY}(uuid) FROM hyperchat_app; GRANT ALL PRIVILEGES ON FUNCTION "
     f"public.{APPLY}(uuid) TO public", {"PUBLIC"}, None),
])
def test_a_fn_acls_value_must_follow_the_grant_text(sql, entry, problem):
    got = _registry("0050", [sql], delta=_with(fn_acls={APPLY: frozenset(entry)}))
    assert got == ([] if problem is None else [problem])


def test_the_0035_revokes_must_produce_its_owner_only_values():
    """0035 creates two functions (no previous value: they start empty AND with PUBLIC / every runtime role) and
    REVOKEs ALL from all of them: owner only either way, so only frozenset() matches."""
    assert _registry("0035") == []
    delta = {**verify.HEAD_DELTAS["0035"], "fn_acls": {**verify.HEAD_DELTAS["0035"]["fn_acls"],
                                                        "payment_accounting_ack_guard": frozenset({"PUBLIC"})}}
    assert _registry("0035", delta=delta) == ["function_acl_value:payment_accounting_ack_guard"]
    stmts, _ = _head_inputs("0035")
    kept = [s for s in stmts if "REVOKE ALL ON FUNCTION public.payment_accounting_ack_guard" not in s]
    assert len(kept) == len(stmts) - 1
    assert acl_value_problems("0035", kept, verify.HEAD_DELTAS["0035"]) == [
        "function_acl_underived:payment_accounting_ack_guard"]  # its default is unknowable from the text


def test_a_column_grant_needs_its_column_acls_entry():
    """N12: a column privilege is modelled; without (or with a different) column_acls entry it is a value problem,
    and a column grant WITH GRANT OPTION still fails closed."""
    sql = [f"GRANT UPDATE (status) ON public.{PWE} TO hyperchat_worker"]
    assert _registry("0050", sql, delta=_with(table_acls={PWE: PWE_0034})) == [f"column_acl_value:{PWE}"]
    entry = {PWE: frozenset({("status", "hyperchat_worker", "UPDATE")})}
    assert _registry("0050", sql, delta=_with(table_acls={PWE: PWE_0034}, column_acls=entry)) == []
    assert _registry("0050", [sql[0] + " WITH GRANT OPTION"], delta=_with(table_acls={PWE: PWE_0034},
                                                                          column_acls=entry)) == [
        f"acl_unmodelled:column:{PWE}", f"column_acl_value:{PWE}"]  # and the clause is not applied
    # a table-level REVOKE takes the column privileges with it (PostgreSQL's rule)
    assert _registry("0050", [*sql, f"REVOKE UPDATE ON public.{PWE} FROM hyperchat_worker"],
                     delta=_with(table_acls={PWE: PWE_0034})) == []


@pytest.mark.parametrize("sql", [
    f"GRANT SELECT ON public.{PWE} TO hyperchat_auth WITH GRANT OPTION",
    f"REVOKE GRANT OPTION FOR SELECT ON public.{PWE} FROM hyperchat_readonly",
    f"GRANT SELECT ON public.{PWE} TO hyperchat_auth GRANTED BY hyperchat_owner",
    f"GRANT ALL ON public.{PWE} TO hyperchat_auth",  # PG15 and PG17 differ (MAINTAIN)
    f"GRANT SELECT ON public.{PWE} TO CURRENT_USER",
    f"REVOKE SELECT ON public.{PWE} FROM hyperchat_owner",
    f'GRANT SELECT ON public.{PWE} TO "hyperchat-x"',
    f"GRANT SELEC ON public.{PWE} TO hyperchat_auth",
    f"GRANT USAGE ON FUNCTION public.{APPLY}(uuid) TO hyperchat_auth",
])
def test_a_clause_the_registry_cannot_express_fails_closed(sql):
    kind, name = ("function", APPLY) if "FUNCTION" in sql else ("table", PWE)
    key = "fn_acls" if kind == "function" else "table_acls"
    value = frozenset({"hyperchat_app"}) if kind == "function" else PWE_0034
    assert f"acl_unmodelled:{kind}:{name}" in _registry("0050", [sql], delta=_with(**{key: {name: value}}))


def test_a_scoped_grant_in_dynamic_sql_fails_closed_even_with_an_entry():
    sql = f"DO $$ BEGIN EXECUTE 'GRANT DELETE ON public.{PWE} TO hyperchat_worker'; END $$"
    entry = {**PWE_0034, "hyperchat_worker": ("DELETE",)}
    assert f"acl_dynamic:table:{PWE}" in _registry("0050", [sql], delta=_with(table_acls={PWE: entry}))
    fn = f"DO $$ BEGIN EXECUTE 'REVOKE ALL ON FUNCTION public.{APPLY}(uuid) FROM hyperchat_app'; END $$"
    assert f"acl_dynamic:function:{APPLY}" in _registry("0050", [fn], delta=_with(fn_acls={APPLY: frozenset()}))
    prose = "CREATE FUNCTION public.f() RETURNS void LANGUAGE plpgsql AS $$ BEGIN RAISE 'revoke it'; END $$"
    assert _registry("0050", [prose]) == []  # lower-case prose in a body is not SQL


def test_a_dropped_object_starts_unknown_and_its_text_must_decide_its_acl():
    drop = f"DROP TABLE IF EXISTS public.{PWE}"
    assert _registry("0050", [drop], delta=_with(table_acls={PWE: PWE_0034})) == [f"table_acl_underived:{PWE}"]
    assert _registry("0050", [drop]) == [f"table_acl_underived:{PWE}"]  # no entry: the claim is the old value
    rebuilt = [drop, f"REVOKE ALL ON public.{PWE} FROM {EVERY_RUNTIME}",
               f"GRANT SELECT ON public.{PWE} TO hyperchat_readonly"]
    assert _registry("0050", rebuilt, delta=_with(table_acls={PWE: {"hyperchat_readonly": ("SELECT",)}})) == []
    partly = [drop, f"REVOKE ALL ON public.{PWE} FROM PUBLIC", f"GRANT SELECT ON public.{PWE} TO hyperchat_readonly"]
    assert _registry("0050", partly, delta=_with(table_acls={PWE: {"hyperchat_readonly": ("SELECT",)}})) == [
        f"table_acl_underived:{PWE}"]  # a default grant to a runtime role may survive: the text does not decide
    redo = [f"DROP FUNCTION public.{APPLY}(uuid)"]
    assert _registry("0050", redo) == [f"function_acl_underived:{APPLY}"]
    redo.append(f"REVOKE ALL ON FUNCTION public.{APPLY}(uuid) FROM {EVERY_RUNTIME}")
    redo.append(f"GRANT EXECUTE ON FUNCTION public.{APPLY}(uuid) TO hyperchat_app")
    assert _registry("0050", redo, delta=_with(fn_acls={APPLY: frozenset({"hyperchat_app"})})) == []
    assert _registry("0050", redo, delta=_with(fn_acls={APPLY: frozenset()})) == [f"function_acl_value:{APPLY}"]


def test_the_previous_value_is_the_previous_heads_not_the_0034_one(heads):
    """9998 narrows payment_webhook_events to app SELECT + readonly SELECT; at 0061 a REVOKE from readonly leaves app
    SELECT only (from 0034's value it would leave app SELECT, INSERT)."""
    sql = [f"REVOKE SELECT ON public.{PWE} FROM hyperchat_readonly"]
    assert acl_value_problems("0061", sql, _with(table_acls={PWE: {"hyperchat_app": ("SELECT",)}})) == []
    assert acl_value_problems("0061", sql, _with(table_acls={PWE: {"hyperchat_app": ("SELECT", "INSERT")}})) == [
        f"table_acl_value:{PWE}"]
    # a relation new at 9998 (SECRETS) and a function adopted there (HMAC) have no previous value: an entry needs
    # text that decides it (an adopted function's ACL comes from older migrations, so its adopting text must set it)
    # every role registered at the head counts as a possible holder (PAYREC, and 0054's roles folded under 9998)
    everyone = ", ".join((*sorted(set(head_expectations("9998").roles) - {verify.OWNER, verify.MIGRATOR}), "PUBLIC"))
    hmac = [f"REVOKE ALL ON FUNCTION public.{HMAC}(bytea, bytea) FROM {everyone}"]
    assert acl_value_problems("9998", hmac, _with(table_acls={SECRETS: verify.OWNER_ONLY})) == [
        f"table_acl_underived:{SECRETS}"]
    assert acl_value_problems("9998", [f"REVOKE ALL ON FUNCTION public.{HMAC}(bytea, bytea) FROM {EVERY_RUNTIME}"],
                              _with()) == [f"function_acl_underived:{HMAC}"]
    assert acl_value_problems("9998", [*hmac, f"REVOKE ALL ON public.{SECRETS} FROM {everyone}"],
                              _with(table_acls={SECRETS: verify.OWNER_ONLY})) == []
    assert acl_value_problems("9998", hmac, _with()) == []  # no table entry: no claim (I10 reports it unverified)
    assert acl_value_problems("9998", [], _with()) == [f"function_acl_underived:{HMAC}"]
    # an adopted entry's acl is the claim when no fn_acls entry replaces it
    adopted = {HMAC: {"expect": HMAC_EXPECT, "pin": heads, "acl": frozenset({"hyperchat_app"})}}
    grant = [*hmac, f"GRANT EXECUTE ON FUNCTION public.{HMAC}(bytea, bytea) TO hyperchat_app"]
    assert acl_value_problems("9998", grant, _with(adopted=adopted)) == []
    assert acl_value_problems("9998", hmac, _with(adopted=adopted)) == [f"function_acl_value:{HMAC}"]


FIXTURE_0061 = json.loads((Path(__file__).with_name("verify_head_snapshot_0061.json")).read_text(encoding="utf-8"))


def test_0061_registers_no_payment_delta_and_is_pinned():
    """Head 0061 (T19 display-name audit table): no payment-object delta, so every I10 expectation is 0060's exactly;
    pinned by the 0061 fixture (generated from this verifier)."""
    snap = snapshot.canonical(after_fields("0061"))
    assert list(FIXTURE_0061["heads"]) == ["0061"] and snapshot.digest(snap) == FIXTURE_0061["heads"]["0061"]
    assert snap == FIXTURE_0061["snapshots"][FIXTURE_0061["heads"]["0061"]]
    assert snapshot.behaviour(i10_problems, snap, "0061") == FIXTURE_0061["behaviours"][
        FIXTURE_0061["behaviour_heads"]["0061"]]
    assert snap == snapshot.canonical(after_fields("0060"))
    assert found(at("0061"), "0061") == []


FIXTURE_0068 = json.loads((Path(__file__).with_name("verify_head_snapshot_0068.json")).read_text(encoding="utf-8"))


def test_0068_agency_commission_rates_move_no_payment_expectation():
    """Head 0068 (Partner Program commission-rate store): no payment object; its expectations are 0067's exactly;
    pinned by its fixture."""
    snap = snapshot.canonical(after_fields("0068"))
    assert list(FIXTURE_0068["heads"]) == ["0068"] and snapshot.digest(snap) == FIXTURE_0068["heads"]["0068"]
    assert snap == FIXTURE_0068["snapshots"][FIXTURE_0068["heads"]["0068"]]
    assert snapshot.behaviour(i10_problems, snap, "0068") == FIXTURE_0068["behaviours"][
        FIXTURE_0068["behaviour_heads"]["0068"]]
    assert snap == snapshot.canonical(after_fields("0067"))
    assert found(at("0068"), "0068") == []


FIXTURE_0070 = json.loads((Path(__file__).with_name("verify_head_snapshot_0070.json")).read_text(encoding="utf-8"))


def test_0070_agency_termination_moves_no_payment_expectation():
    """Head 0070 (Partner Program termination and agency closure): no payment object; its expectations are 0069's
    exactly; pinned by its fixture."""
    snap = snapshot.canonical(after_fields("0070"))
    assert list(FIXTURE_0070["heads"]) == ["0070"] and snapshot.digest(snap) == FIXTURE_0070["heads"]["0070"]
    assert snap == FIXTURE_0070["snapshots"][FIXTURE_0070["heads"]["0070"]]
    assert snapshot.behaviour(i10_problems, snap, "0070") == FIXTURE_0070["behaviours"][
        FIXTURE_0070["behaviour_heads"]["0070"]]
    assert snap == snapshot.canonical(after_fields("0069"))
    assert found(at("0070"), "0070") == []


ACCRUAL_HEAD = "0073"  # Partner Program commission accrual
FIXTURE_ACCRUAL = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{ACCRUAL_HEAD}.json")).read_text(
    encoding="utf-8"))
ACCRUAL_FNS = ("agency_commission_post", "agency_commission_post_pending")


def test_the_accrual_head_adds_only_its_posters_and_table():
    """Commission accrual: one new relation (catalog only) guarded by 0067's append-only function, two definers for the
    poster role only; no PAY-15 or 0067 expectation moves (the 0067 posters keep their pins); pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(ACCRUAL_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(ACCRUAL_HEAD))
    assert list(FIXTURE_ACCRUAL["heads"]) == [ACCRUAL_HEAD]
    assert snapshot.digest(snap) == FIXTURE_ACCRUAL["heads"][ACCRUAL_HEAD]
    assert snap == FIXTURE_ACCRUAL["snapshots"][FIXTURE_ACCRUAL["heads"][ACCRUAL_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, ACCRUAL_HEAD) == FIXTURE_ACCRUAL["behaviours"][
        FIXTURE_ACCRUAL["behaviour_heads"][ACCRUAL_HEAD]]
    d = verify.HEAD_DELTAS[ACCRUAL_HEAD]
    assert set(snap["functions"]) - set(before["functions"]) == set(ACCRUAL_FNS)
    assert {n: snap["pins"][n] for n in ACCRUAL_FNS} == d["pins"]
    assert set(snap["definers"]) - set(before["definers"]) == set(ACCRUAL_FNS)
    assert {n: snap["fn_acls"][n] for n in ACCRUAL_FNS} == {n: ["hyperchat_ledger"] for n in ACCRUAL_FNS}
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"agency_commission_accruals.agency_commission_accruals_append_only{x}" for x in ("", "_truncate")}
    assert snap["no_data_relations"] == sorted({*before["no_data_relations"], "agency_commission_accruals"})
    for major, acl in snap["table_acl"].items():
        added = {tuple(e) for e in acl} - {tuple(e) for e in before["table_acl"][major]}
        assert {e[0] for e in added} == {"agency_commission_accruals"}
        assert {(g, p) for _, g, p in added if g != "hyperchat_owner"} == {("hyperchat_readonly", "SELECT")}
    rest = {k: v for k, v in snap.items() if k not in ("functions", "pins", "definers", "fn_acls", "triggers",
                                                       "no_data_relations", "table_acl", "read_relations",
                                                       "owned_relations", "rights_relations", "trigger_relations",
                                                       "runtime_rights")}
    assert rest == {k: v for k, v in before.items() if k in rest}  # nothing else moved
    for k in ("functions", "pins", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in ACCRUAL_FNS} == before[k], k
    assert found(at(ACCRUAL_HEAD), ACCRUAL_HEAD) == []


INVOICING_HEAD = "0074"  # Partner Program invoicing
FIXTURE_INVOICING = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{INVOICING_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_invoicing_head_moves_no_payment_expectation():
    """Head 0074 (Partner Program invoicing, fail-closed): new partner tables and definers only, none a payment
    object; its expectations are the accrual head's exactly (it reads the ledger, never writes it)."""
    snap = snapshot.canonical(after_fields(INVOICING_HEAD))
    assert list(FIXTURE_INVOICING["heads"]) == [INVOICING_HEAD]
    assert snapshot.digest(snap) == FIXTURE_INVOICING["heads"][INVOICING_HEAD]
    assert snap == FIXTURE_INVOICING["snapshots"][FIXTURE_INVOICING["heads"][INVOICING_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, INVOICING_HEAD) == FIXTURE_INVOICING["behaviours"][
        FIXTURE_INVOICING["behaviour_heads"][INVOICING_HEAD]]
    assert snap == snapshot.canonical(after_fields(ACCRUAL_HEAD))
    assert found(at(INVOICING_HEAD), INVOICING_HEAD) == []


PAYOUT_HEAD = "0075"  # shared ledger W5, payout architecture (shadow only)
FIXTURE_PAYOUT = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{PAYOUT_HEAD}.json")).read_text(
    encoding="utf-8"))
PAYOUT_FNS = ("ledger_payout_figures", "ledger_payout_shadow_build", "ledger_shadow_adjustment_record",
              "ledger_adjustments_guard")
PAYOUT_TABLES = ("ledger_payout_rules", "ledger_review_thresholds", "ledger_adjustments", "ledger_payout_instructions",
                 "ledger_payout_instruction_voids")


def test_the_payout_head_adds_only_its_tables_and_functions():
    """W5 (shadow only): five catalog-only relations guarded by 0067's append-only function, one definer for the
    poster role, three owner-only functions; no PAY-15, 0067 or 0072 expectation moves; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(PAYOUT_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(PAYOUT_HEAD))
    assert list(FIXTURE_PAYOUT["heads"]) == [PAYOUT_HEAD]
    assert snapshot.digest(snap) == FIXTURE_PAYOUT["heads"][PAYOUT_HEAD]
    assert snap == FIXTURE_PAYOUT["snapshots"][FIXTURE_PAYOUT["heads"][PAYOUT_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, PAYOUT_HEAD) == FIXTURE_PAYOUT["behaviours"][
        FIXTURE_PAYOUT["behaviour_heads"][PAYOUT_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == set(PAYOUT_FNS)
    assert {n: snap["pins"][n] for n in PAYOUT_FNS} == verify.HEAD_DELTAS[PAYOUT_HEAD]["pins"]
    assert set(snap["definers"]) - set(before["definers"]) == {"ledger_payout_shadow_build"}
    assert {n: snap["fn_acls"][n] for n in PAYOUT_FNS} == {
        n: (["hyperchat_ledger"] if n == "ledger_payout_shadow_build" else []) for n in PAYOUT_FNS}
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        *(f"{t}.{t}_append_only{x}" for t in PAYOUT_TABLES for x in ("", "_truncate")),
        "ledger_adjustments.ledger_adjustments_guard"}
    assert snap["no_data_relations"] == sorted({*before["no_data_relations"], *PAYOUT_TABLES})
    for k in ("functions", "pins", "fn_acls"):  # the 0072 seams and every earlier pin are unchanged
        assert {n: v for n, v in snap[k].items() if n not in PAYOUT_FNS} == before[k], k
    assert found(at(PAYOUT_HEAD), PAYOUT_HEAD) == []


ATTEMPTS_HEAD = "0076"  # W1 donation intents and payment attempts
FIXTURE_ATTEMPTS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{ATTEMPTS_HEAD}.json")).read_text(
    encoding="utf-8"))
ATTEMPT_FNS = {"donations_intent_guard", "donation_intent_sibling_paid", "payment_attempt_mark_final",
               "donation_intents_purge_ip", "payment_refund_confirm"}


def test_the_attempts_head_adds_its_guard_definers_and_table_and_repins_only_the_receive_definers():
    """Head 0076 (W1): the five new functions, the donations and confirmations triggers, the two tables, and new pins for the two receive
    definers (one added branch each); every other expectation is the payout head's (W5)."""
    before = snapshot.canonical(after_fields(PAYOUT_HEAD))
    snap = snapshot.canonical(after_fields(ATTEMPTS_HEAD))
    assert list(FIXTURE_ATTEMPTS["heads"]) == [ATTEMPTS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_ATTEMPTS["heads"][ATTEMPTS_HEAD]
    assert snap == FIXTURE_ATTEMPTS["snapshots"][FIXTURE_ATTEMPTS["heads"][ATTEMPTS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, ATTEMPTS_HEAD) == FIXTURE_ATTEMPTS["behaviours"][
        FIXTURE_ATTEMPTS["behaviour_heads"][ATTEMPTS_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == ATTEMPT_FNS
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == ATTEMPT_FNS | {
        "razorpay_webhook_receive", "stripe_webhook_receive"}
    assert set(snap["definers"]) - set(before["definers"]) == {"payment_attempt_mark_final",
                                                                "donation_intents_purge_ip", "payment_refund_confirm"}
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        "donations.donations_intent_guard", "payment_refund_confirmations.payment_refund_confirmations_guard",
        "payment_refund_confirmations.payment_refund_confirmations_guard_truncate"}
    assert snap["runtime_rights"]["donation_intents"] == [["hyperchat_app", "INSERT"], ["hyperchat_app", "SELECT"]]
    assert snap["runtime_rights"]["payment_refund_confirmations"] == []  # readonly SELECT only; the definer writes
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in ATTEMPT_FNS} == before[k], k
    assert snap["roles"] == before["roles"]
    assert found(at(ATTEMPTS_HEAD), ATTEMPTS_HEAD) == []


SCAN_HEAD = "0077"  # Partner Program invoice scan (D2)
FIXTURE_SCAN = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{SCAN_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_invoice_scan_head_adds_only_its_role():
    """Head 0077 (owner decision D2): the scanner role (LOGIN NOINHERIT, schema USAGE) is the only expectation it adds;
    every other expectation is the attempts head's (0076) exactly."""
    snap = snapshot.canonical(after_fields(SCAN_HEAD))
    assert list(FIXTURE_SCAN["heads"]) == [SCAN_HEAD]
    assert snapshot.digest(snap) == FIXTURE_SCAN["heads"][SCAN_HEAD]
    assert snap == FIXTURE_SCAN["snapshots"][FIXTURE_SCAN["heads"][SCAN_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, SCAN_HEAD) == FIXTURE_SCAN["behaviours"][
        FIXTURE_SCAN["behaviour_heads"][SCAN_HEAD]]
    before = snapshot.canonical(after_fields(ATTEMPTS_HEAD))
    changed = {k for k in snap if snap[k] != before[k]}
    assert changed <= {"roles", "schema_usage"}, changed
    assert found(at(SCAN_HEAD), SCAN_HEAD) == []


SIGNUPS_HEAD = "0078"  # Partner Program signups wiring (CR-07)
FIXTURE_SIGNUPS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{SIGNUPS_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_signups_head_moves_no_payment_expectation():
    """Head 0078 (CR-07; OD-P1/P2/P6): a signup table, four app definers and a trigger, none a payment object; its
    expectations are the invoice scan head's (0077) exactly."""
    snap = snapshot.canonical(after_fields(SIGNUPS_HEAD))
    assert list(FIXTURE_SIGNUPS["heads"]) == [SIGNUPS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_SIGNUPS["heads"][SIGNUPS_HEAD]
    assert snap == FIXTURE_SIGNUPS["snapshots"][FIXTURE_SIGNUPS["heads"][SIGNUPS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, SIGNUPS_HEAD) == FIXTURE_SIGNUPS["behaviours"][
        FIXTURE_SIGNUPS["behaviour_heads"][SIGNUPS_HEAD]]
    assert snap == snapshot.canonical(after_fields(SCAN_HEAD))
    assert found(at(SIGNUPS_HEAD), SIGNUPS_HEAD) == []


RESET_HEAD = "0079"  # Partner Program agency owner password reset
FIXTURE_RESET = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{RESET_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_agency_reset_head_moves_no_payment_expectation():
    """Head 0079: a closed table and two hyperchat_auth definers, none a payment object; its expectations are the
    signups head's (0078) exactly."""
    snap = snapshot.canonical(after_fields(RESET_HEAD))
    assert list(FIXTURE_RESET["heads"]) == [RESET_HEAD]
    assert snapshot.digest(snap) == FIXTURE_RESET["heads"][RESET_HEAD]
    assert snap == FIXTURE_RESET["snapshots"][FIXTURE_RESET["heads"][RESET_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, RESET_HEAD) == FIXTURE_RESET["behaviours"][
        FIXTURE_RESET["behaviour_heads"][RESET_HEAD]]
    assert snap == snapshot.canonical(after_fields(SIGNUPS_HEAD))
    assert found(at(RESET_HEAD), RESET_HEAD) == []


HOLDS_HEAD = "0080"  # Partner Program suspension, reinstatement and holds
FIXTURE_HOLDS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{HOLDS_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_agency_holds_head_moves_no_payment_expectation():
    """Head 0080: partner tables and functions only (the pinned commission poster untouched); its expectations are the
    reset head's (0079) exactly."""
    snap = snapshot.canonical(after_fields(HOLDS_HEAD))
    assert list(FIXTURE_HOLDS["heads"]) == [HOLDS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_HOLDS["heads"][HOLDS_HEAD]
    assert snap == FIXTURE_HOLDS["snapshots"][FIXTURE_HOLDS["heads"][HOLDS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, HOLDS_HEAD) == FIXTURE_HOLDS["behaviours"][
        FIXTURE_HOLDS["behaviour_heads"][HOLDS_HEAD]]
    assert snap == snapshot.canonical(after_fields(RESET_HEAD))
    assert found(at(HOLDS_HEAD), HOLDS_HEAD) == []


MARGINS_HEAD = "0081"  # Partner Program margins (OD-P8)
FIXTURE_MARGINS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{MARGINS_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_margins_head_moves_no_payment_expectation():
    """Head 0081: partner tables, read-only margin definers and the rate setter redrawn; the ledger and the commission
    poster untouched. Its expectations are the holds head's (0080) exactly."""
    snap = snapshot.canonical(after_fields(MARGINS_HEAD))
    assert list(FIXTURE_MARGINS["heads"]) == [MARGINS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_MARGINS["heads"][MARGINS_HEAD]
    assert snap == FIXTURE_MARGINS["snapshots"][FIXTURE_MARGINS["heads"][MARGINS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, MARGINS_HEAD) == FIXTURE_MARGINS["behaviours"][
        FIXTURE_MARGINS["behaviour_heads"][MARGINS_HEAD]]
    assert snap == snapshot.canonical(after_fields(HOLDS_HEAD))
    assert found(at(MARGINS_HEAD), MARGINS_HEAD) == []


IDENTITY_HEAD = "0082"  # PAN identity matching, prepared and disabled (OD-P9)
FIXTURE_IDENTITY = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{IDENTITY_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_identity_matching_head_moves_no_payment_expectation():
    """Head 0082: closed KYC tables and new definers only. Its expectations are the margins head's (0081) exactly."""
    snap = snapshot.canonical(after_fields(IDENTITY_HEAD))
    assert list(FIXTURE_IDENTITY["heads"]) == [IDENTITY_HEAD]
    assert snapshot.digest(snap) == FIXTURE_IDENTITY["heads"][IDENTITY_HEAD]
    assert snap == FIXTURE_IDENTITY["snapshots"][FIXTURE_IDENTITY["heads"][IDENTITY_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, IDENTITY_HEAD) == FIXTURE_IDENTITY["behaviours"][
        FIXTURE_IDENTITY["behaviour_heads"][IDENTITY_HEAD]]
    assert snap == snapshot.canonical(after_fields(MARGINS_HEAD))
    assert found(at(IDENTITY_HEAD), IDENTITY_HEAD) == []


STRIPE_LEDGER_HEAD = "0083"  # shared ledger W7, Stripe shadow postings (NEW-L1)
FIXTURE_STRIPE_LEDGER = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{STRIPE_LEDGER_HEAD}.json"))
                                   .read_text(encoding="utf-8"))
STRIPE_LEDGER_FNS = {"ledger_post_stripe_donation", "ledger_post_stripe_pending", "ledger_fx_unsettled"}


def test_the_stripe_ledger_head_adds_its_posters_and_fx_table_and_repins_nothing():
    """Head 0083 (W7): three new functions, the FX table and its append-only triggers; every other
    expectation is the preceding head's (head-agnostic: whichever head precedes 0083 in HEAD_DELTAS)."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(STRIPE_LEDGER_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(STRIPE_LEDGER_HEAD))
    assert list(FIXTURE_STRIPE_LEDGER["heads"]) == [STRIPE_LEDGER_HEAD]
    assert snapshot.digest(snap) == FIXTURE_STRIPE_LEDGER["heads"][STRIPE_LEDGER_HEAD]
    assert snap == FIXTURE_STRIPE_LEDGER["snapshots"][FIXTURE_STRIPE_LEDGER["heads"][STRIPE_LEDGER_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, STRIPE_LEDGER_HEAD) == FIXTURE_STRIPE_LEDGER["behaviours"][
        FIXTURE_STRIPE_LEDGER["behaviour_heads"][STRIPE_LEDGER_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == STRIPE_LEDGER_FNS
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == STRIPE_LEDGER_FNS
    assert set(snap["definers"]) - set(before["definers"]) == {"ledger_post_stripe_donation",
                                                                "ledger_post_stripe_pending"}
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        "ledger_fx_provisional.ledger_fx_provisional_append_only",
        "ledger_fx_provisional.ledger_fx_provisional_append_only_truncate"}
    assert snap["runtime_rights"]["ledger_fx_provisional"] == []
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in STRIPE_LEDGER_FNS} == before[k], k
    assert snap["roles"] == before["roles"]
    assert found(at(STRIPE_LEDGER_HEAD), STRIPE_LEDGER_HEAD) == []


REVERSALS_B_HEAD = "0084"  # W4 B reversal alerts and the fail-closed payout clearance
FIXTURE_REVERSALS_B = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{REVERSALS_B_HEAD}.json")).read_text(
    encoding="utf-8"))
REVERSALS_B_FNS = {"payment_payout_block_rows", "payment_payout_gate", "payment_payout_clearance_issue",
                   "payment_payout_clearance_check", "payment_accounting_settle_failed", "payment_reversal_monitor",
                   "payment_reversal_monitor_failed", "payout_blocks_in_force"}


def test_the_reversals_b_head_adds_its_definers_and_clearances_and_moves_no_earlier_pin():
    """Head 0084 (W4 B): eight new definers, the reversal monitor's run record, the mismatch resolutions, the append-only clearances (0034's guard), no receive definer or PAY-15
    pin re-rendered; every other expectation is the Stripe ledger head's (0083)."""
    before = snapshot.canonical(after_fields(STRIPE_LEDGER_HEAD))
    snap = snapshot.canonical(after_fields(REVERSALS_B_HEAD))
    assert list(FIXTURE_REVERSALS_B["heads"]) == [REVERSALS_B_HEAD]
    assert snapshot.digest(snap) == FIXTURE_REVERSALS_B["heads"][REVERSALS_B_HEAD]
    assert snap == FIXTURE_REVERSALS_B["snapshots"][FIXTURE_REVERSALS_B["heads"][REVERSALS_B_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, REVERSALS_B_HEAD) == FIXTURE_REVERSALS_B["behaviours"][
        FIXTURE_REVERSALS_B["behaviour_heads"][REVERSALS_B_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == REVERSALS_B_FNS
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == REVERSALS_B_FNS
    assert set(snap["definers"]) - set(before["definers"]) == REVERSALS_B_FNS
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        "payment_payout_clearances.payment_payout_clearances_guard",
        "payment_payout_clearances.payment_payout_clearances_guard_truncate",
        "payment_evidence_mismatch_resolutions.payment_evidence_mismatch_resolutions_guard",
        "payment_evidence_mismatch_resolutions.payment_evidence_mismatch_resolutions_guard_truncate"}
    assert snap["runtime_rights"]["payment_payout_clearances"] == []  # readonly SELECT only; the definer writes
    assert snap["runtime_rights"]["payment_reversal_monitor_runs"] == []
    assert snap["runtime_rights"]["payment_evidence_mismatch_resolutions"] == []  # the owner alone resolves
    assert snap["fn_acls"]["payout_blocks_in_force"] == []  # owner only: the payout build calls it
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in REVERSALS_B_FNS} == before[k], k
    assert snap["roles"] == before["roles"]
    assert found(at(REVERSALS_B_HEAD), REVERSALS_B_HEAD) == []


REVERSALS_C_HEAD = "0085"  # W4 C: OD-11 (a) H-BOTH and resolve-both
FIXTURE_REVERSALS_C = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{REVERSALS_C_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_reversals_c_head_adds_resolve_both_the_charge_snapshots_and_moves_two_pins():
    """Head 0085 (W4 C): the owner-only resolve-both definer, the charge snapshot parser and append-only table, new
    core and Stripe receive pins; nothing else moves (0084's)."""
    before = snapshot.canonical(after_fields(REVERSALS_B_HEAD))
    snap = snapshot.canonical(after_fields(REVERSALS_C_HEAD))
    new = {"payment_accounting_resolve_both", "stripe_charge_parse"}
    assert list(FIXTURE_REVERSALS_C["heads"]) == [REVERSALS_C_HEAD]
    assert snapshot.digest(snap) == FIXTURE_REVERSALS_C["heads"][REVERSALS_C_HEAD]
    assert snap == FIXTURE_REVERSALS_C["snapshots"][FIXTURE_REVERSALS_C["heads"][REVERSALS_C_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, REVERSALS_C_HEAD) == FIXTURE_REVERSALS_C["behaviours"][
        FIXTURE_REVERSALS_C["behaviour_heads"][REVERSALS_C_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == new
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == new | {
        "donation_accounting_core", "stripe_webhook_receive", "payment_evidence_fp", "payment_accounting_keep",
        "payment_accounting_set_state", "payment_accounting_state_guard", "payment_payout_block_rows",
        "payment_reversal_monitor"}  # OD-2 and C1 re-render these (coordinator 2026-12-08)
    assert set(snap["definers"]) - set(before["definers"]) == {"payment_accounting_resolve_both"}
    assert snap["fn_acls"]["payment_accounting_resolve_both"] == [] and snap["fn_acls"]["stripe_charge_parse"] == []
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        "stripe_charge_snapshots.stripe_charge_snapshots_guard",
        "stripe_charge_snapshots.stripe_charge_snapshots_guard_truncate"}
    assert snap["runtime_rights"]["stripe_charge_snapshots"] == []  # readonly SELECT only; the receive writes
    assert snap["functions"]["payment_accounting_set_state"]["args"].endswith("p_stripe_mode text")
    assert snap["roles"] == before["roles"]
    assert found(at(REVERSALS_C_HEAD), REVERSALS_C_HEAD) == []


SLUG_HEAD = "0086"  # E8 creator slug immutability
FIXTURE_SLUG = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{SLUG_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_slug_head_moves_no_payment_expectation():
    """Head 0086 (E8): triggers on streamers and its slug-keyed tables only; its expectations are the previous head's
    (0085) exactly; pinned by its fixture."""
    snap = snapshot.canonical(after_fields(SLUG_HEAD))
    assert list(FIXTURE_SLUG["heads"]) == [SLUG_HEAD] and snapshot.digest(snap) == FIXTURE_SLUG["heads"][SLUG_HEAD]
    assert snap == FIXTURE_SLUG["snapshots"][FIXTURE_SLUG["heads"][SLUG_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, SLUG_HEAD) == FIXTURE_SLUG["behaviours"][
        FIXTURE_SLUG["behaviour_heads"][SLUG_HEAD]]
    assert snap == snapshot.canonical(after_fields(REVERSALS_C_HEAD))
    assert found(at(SLUG_HEAD), SLUG_HEAD) == []


POSTER_HEAD = "0087"  # the ledger poster role (audit 2026-12-06 6.1B, coordinator option C)
FIXTURE_POSTER = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{POSTER_HEAD}.json")).read_text(
    encoding="utf-8"))
WALKERS = {"ledger_post_pending", "agency_commission_post_pending"}


def test_the_poster_head_adds_its_role_and_the_two_walker_grants_only():
    """Head 0087: hyperchat_ledger_poster (LOGIN NOINHERIT, schema USAGE) and EXECUTE on the two pending walkers next to
    hyperchat_ledger (still NOLOGIN, as 0067 pins it); every other expectation is the previous head's exactly."""
    previous = verify.EXPECTED_HEADS[verify.EXPECTED_HEADS.index(POSTER_HEAD) - 1]
    snap = snapshot.canonical(after_fields(POSTER_HEAD))
    assert list(FIXTURE_POSTER["heads"]) == [POSTER_HEAD]
    assert snapshot.digest(snap) == FIXTURE_POSTER["heads"][POSTER_HEAD]
    assert snap == FIXTURE_POSTER["snapshots"][FIXTURE_POSTER["heads"][POSTER_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, POSTER_HEAD) == FIXTURE_POSTER["behaviours"][
        FIXTURE_POSTER["behaviour_heads"][POSTER_HEAD]]
    before = snapshot.canonical(after_fields(previous))
    assert {k for k in snap if snap[k] != before[k]} == {"roles", "schema_usage", "fn_acls"}
    assert {n for n in snap["fn_acls"] if snap["fn_acls"][n] != before["fn_acls"][n]} == WALKERS
    assert all(snap["fn_acls"][n] == ["hyperchat_ledger", "hyperchat_ledger_poster"] for n in WALKERS)
    assert snap["roles"]["hyperchat_ledger_poster"] == {"inherit": False, "login": True}
    assert snap["roles"]["hyperchat_ledger"] == {"inherit": False, "login": False}
    assert found(at(POSTER_HEAD), POSTER_HEAD) == []


W8_HEAD = "0088"  # W8: the Stripe monitor, recovery and reconciler; the W4 gate I20-I22
FIXTURE_W8 = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{W8_HEAD}.json")).read_text(encoding="utf-8"))


def test_the_w8_head_replaces_the_monitor_definers_and_reads_the_blocks_pending_and_alerts():
    """Head 0088: the monitor alert and heartbeat by their new signatures, four new definers, readiness, the gate and
    the block rows re-pinned; the verifier reads the blocks view, the pending evidence, the findings and (data_reads)
    system_alerts; nothing else moves (0085's)."""
    before = snapshot.canonical(after_fields(POSTER_HEAD))
    snap = snapshot.canonical(after_fields(W8_HEAD))
    assert list(FIXTURE_W8["heads"]) == [W8_HEAD]
    assert snapshot.digest(snap) == FIXTURE_W8["heads"][W8_HEAD]
    assert snap == FIXTURE_W8["snapshots"][FIXTURE_W8["heads"][W8_HEAD]]
    new = {"payment_stripe_coverage", "payment_reconciler_record", "payment_monitor_expiry_alerts",
           "payment_recover_captured_stripe"}
    assert set(snap["functions"]) - set(before["functions"]) == new
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == new | {
        "payment_monitor_alert", "payment_monitor_heartbeat", "payment_launch_readiness", "payment_payout_gate",
        "payment_payout_block_rows"}
    assert snap["functions"]["payment_monitor_alert"]["args"].startswith("p_provider text")
    assert snap["fn_acls"]["payment_recover_captured_stripe"] == ["hyperchat_payrecovery"]
    assert snap["roles"] == before["roles"]
    assert found(at(W8_HEAD), W8_HEAD) == []


def test_data_reads_names_only_an_earlier_registered_relation():
    """0088's data_reads key loosens nothing silently: a relation it names must be registered at an earlier head."""
    deltas = dict(verify.HEAD_DELTAS)
    deltas["9999"] = verify._delta("test", data_reads=frozenset({"no_such_relation"}))
    with pytest.raises(AssertionError):
        verify._check_registry(deltas)


REFUND_READ_HEAD = "0089"  # B5: the refund-queue admin list
FIXTURE_REFUND_READ = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{REFUND_READ_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_refund_read_head_adds_only_the_apps_select_on_the_queue_view():
    """Head 0089 (B5): the queue view becomes watched, hyperchat_app gains SELECT on it and nothing else moves; every
    other expectation, the confirmations' included, is the preceding head's (whichever precedes 0089)."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(REFUND_READ_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(REFUND_READ_HEAD))
    assert list(FIXTURE_REFUND_READ["heads"]) == [REFUND_READ_HEAD]
    assert snapshot.digest(snap) == FIXTURE_REFUND_READ["heads"][REFUND_READ_HEAD]
    assert snap == FIXTURE_REFUND_READ["snapshots"][FIXTURE_REFUND_READ["heads"][REFUND_READ_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, REFUND_READ_HEAD) == FIXTURE_REFUND_READ["behaviours"][
        FIXTURE_REFUND_READ["behaviour_heads"][REFUND_READ_HEAD]]
    mine = "payment_refund_queue"
    assert snap["runtime_rights"][mine] == [["hyperchat_app", "SELECT"]]
    assert snap["runtime_rights"]["payment_refund_confirmations"] == []
    changed = {k for k in snap if snap[k] != before.get(k)}
    lists = {"owned_relations", "read_relations", "rights_relations", "trigger_relations", "no_data_relations"}
    assert changed == {"runtime_rights", "table_acl"} | lists, changed
    for k in lists:  # the view joins each scope list, nothing else does
        assert set(snap[k]) - set(before[k]) == {mine} and set(before[k]) <= set(snap[k]), k
    assert {r: v for r, v in snap["runtime_rights"].items() if r != mine} == {
        r: v for r, v in before["runtime_rights"].items() if r != mine}
    for version, rows in snap["table_acl"].items():  # [relation, role, privilege], per server version
        assert [x for x in rows if x[0] != mine] == [x for x in before["table_acl"][version] if x[0] != mine], version
    assert found(at(REFUND_READ_HEAD), REFUND_READ_HEAD) == []


BATCHES_HEAD = "0090"  # payout path PR-A, shadow payout batches
FIXTURE_BATCHES = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{BATCHES_HEAD}.json")).read_text(
    encoding="utf-8"))
BATCH_FNS = {"ledger_payout_config_guard", "ledger_payout_account_fingerprint", "ledger_payout_walk_prepare",
             "ledger_payout_walk_candidates",
             "ledger_payout_batch_close", "ledger_payout_batch_problem", "ledger_payout_batch_approve",
             "ledger_payout_batch_reject", "ledger_payout_manifest_build"}
BATCH_TABLES = ("ledger_payout_approval_policy", "ledger_payout_batches", "ledger_payout_batch_lines",
                "ledger_payout_batch_events", "ledger_payout_manifests")


def test_the_batches_head_adds_its_tables_guard_and_definers_and_moves_nothing_earlier():
    """Head 0090: five catalog-only append-only tables, the config guard on the 0075 rule and threshold tables and the
    policy, six definers (three for the ledger role, three for the app); no earlier function, pin or ACL moves."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(BATCHES_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(BATCHES_HEAD))
    assert list(FIXTURE_BATCHES["heads"]) == [BATCHES_HEAD]
    assert snapshot.digest(snap) == FIXTURE_BATCHES["heads"][BATCHES_HEAD]
    assert snap == FIXTURE_BATCHES["snapshots"][FIXTURE_BATCHES["heads"][BATCHES_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, BATCHES_HEAD) == FIXTURE_BATCHES["behaviours"][
        FIXTURE_BATCHES["behaviour_heads"][BATCHES_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == BATCH_FNS
    assert set(snap["definers"]) - set(before["definers"]) == BATCH_FNS - {
        "ledger_payout_config_guard", "ledger_payout_account_fingerprint", "ledger_payout_batch_problem"}
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        *(f"{t}.{t}_append_only{x}" for t in BATCH_TABLES for x in ("", "_truncate")),
        *(f"{t}.{t}_config_guard" for t in ("ledger_payout_rules", "ledger_review_thresholds",
                                             "ledger_payout_approval_policy"))}
    assert snap["no_data_relations"] == sorted({*before["no_data_relations"], *BATCH_TABLES})
    for k in ("functions", "pins", "fn_acls"):  # every 0075 / 0076 expectation is unchanged
        assert {n: v for n, v in snap[k].items() if n not in BATCH_FNS} == before[k], k
    assert snap["roles"] == before["roles"]
    assert found(at(BATCHES_HEAD), BATCHES_HEAD) == []


LEGAL_HEAD = "0091"  # legal acceptance L-A (after the payout batches head)
FIXTURE_LEGAL = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{LEGAL_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_legal_acceptance_head_moves_no_payment_expectation():
    """Head 0091: the legal registry, records and activation trigger add no payment object; its expectations are the
    payout batches head's (0090) exactly; pinned by its fixture."""
    snap = snapshot.canonical(after_fields(LEGAL_HEAD))
    assert list(FIXTURE_LEGAL["heads"]) == [LEGAL_HEAD]
    assert snapshot.digest(snap) == FIXTURE_LEGAL["heads"][LEGAL_HEAD]
    assert snap == FIXTURE_LEGAL["snapshots"][FIXTURE_LEGAL["heads"][LEGAL_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, LEGAL_HEAD) == FIXTURE_LEGAL["behaviours"][
        FIXTURE_LEGAL["behaviour_heads"][LEGAL_HEAD]]
    assert snap == snapshot.canonical(after_fields(BATCHES_HEAD))
    assert found(at(LEGAL_HEAD), LEGAL_HEAD) == []



TERMS_HEAD = "0092"  # legal acceptance L-C
FIXTURE_TERMS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{TERMS_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_viewer_terms_head_adds_only_its_intent_trigger():
    """Head 0092: the donation_intents trigger and its function (pinned, EXECUTE nobody) are the only expectations it
    adds; every other expectation is the legal head's (0091) exactly; pinned by its fixture."""
    snap = snapshot.canonical(after_fields(TERMS_HEAD))
    assert list(FIXTURE_TERMS["heads"]) == [TERMS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_TERMS["heads"][TERMS_HEAD]
    assert snap == FIXTURE_TERMS["snapshots"][FIXTURE_TERMS["heads"][TERMS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, TERMS_HEAD) == FIXTURE_TERMS["behaviours"][
        FIXTURE_TERMS["behaviour_heads"][TERMS_HEAD]]
    before = snapshot.canonical(after_fields(LEGAL_HEAD))
    changed = {k for k in snap if snap[k] != before[k]}
    assert changed <= {"functions", "pins", "triggers", "fn_acls"}, changed
    assert set(snap["functions"]) - set(before["functions"]) == {"donation_intents_viewer_terms_guard"}
    assert found(at(TERMS_HEAD), TERMS_HEAD) == []


LEDGER_READS_HEAD = "0093"  # admin ledger reads (read only)
FIXTURE_LEDGER_READS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{LEDGER_READS_HEAD}.json"))
                                  .read_text(encoding="utf-8"))


def test_the_admin_ledger_reads_head_adds_only_its_two_pinned_readers():
    """Head 0093 (read-only definers over the shadow ledger, EXECUTE hyperchat_app): the summary and the entries are
    pinned; every other expectation is the viewer terms head's (0092) exactly; pinned by its fixture."""
    snap = snapshot.canonical(after_fields(LEDGER_READS_HEAD))
    assert list(FIXTURE_LEDGER_READS["heads"]) == [LEDGER_READS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_LEDGER_READS["heads"][LEDGER_READS_HEAD]
    assert snap == FIXTURE_LEDGER_READS["snapshots"][FIXTURE_LEDGER_READS["heads"][LEDGER_READS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, LEDGER_READS_HEAD) == FIXTURE_LEDGER_READS["behaviours"][
        FIXTURE_LEDGER_READS["behaviour_heads"][LEDGER_READS_HEAD]]
    assert found(at(LEDGER_READS_HEAD), LEDGER_READS_HEAD) == []
    before, reads = snapshot.canonical(after_fields(TERMS_HEAD)), set(ADMIN_READS)
    assert not reads & set(before["functions"]) and reads <= set(snap["definers"])
    assert {n: snap["fn_acls"][n] for n in reads} == {n: ["hyperchat_app"] for n in reads}
    for k in ("functions", "pins", "fn_acls"):
        snap[k] = {n: x for n, x in snap[k].items() if n not in reads}
    assert {**snap, "definers": [n for n in snap["definers"] if n not in reads]} == before
SETTLEMENT_HEAD = "0094"  # shared ledger item 5, settlement records
FIXTURE_SETTLEMENT = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{SETTLEMENT_HEAD}.json"))
                                .read_text(encoding="utf-8"))
SETTLEMENT_TABLES = ("ledger_settlement_batches", "ledger_settlements", "ledger_settlement_states",
                     "ledger_settlement_lines", "ledger_settlement_line_states", "ledger_settlement_matches",
                     "ledger_settlement_receipts", "ledger_settlement_reconciliations")
SETTLEMENT_DEFINERS = {"ledger_settlement_import", "ledger_settlement_preview", "ledger_settlement_batches_list",
                       "ledger_settlement_receipts_list", "ledger_settlement_reconciliations_list"}
SETTLEMENT_FNS = SETTLEMENT_DEFINERS | {"ledger_settlement_row_ok", "ledger_settlement_validate", "ledger_settlement_diff",
                                        "ledger_settlement_ready", "ledger_settlement_classify",
                                        "ledger_settlement_rematch", "ledger_settlement_reconcile",
                                        "ledger_settlement_status", "ledger_settlement_receipt_record"}


def test_the_settlement_head_adds_its_functions_tables_and_triggers_and_repins_nothing():
    """Head 0094: fourteen new functions (five definers for hyperchat_app, nine owner-only), eight append-only tables
    with their trigger pairs and the policy table, no runtime right on any; every other expectation is the preceding
    head's (head-agnostic)."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(SETTLEMENT_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(SETTLEMENT_HEAD))
    assert list(FIXTURE_SETTLEMENT["heads"]) == [SETTLEMENT_HEAD]
    assert snapshot.digest(snap) == FIXTURE_SETTLEMENT["heads"][SETTLEMENT_HEAD]
    assert snap == FIXTURE_SETTLEMENT["snapshots"][FIXTURE_SETTLEMENT["heads"][SETTLEMENT_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, SETTLEMENT_HEAD) == FIXTURE_SETTLEMENT["behaviours"][
        FIXTURE_SETTLEMENT["behaviour_heads"][SETTLEMENT_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == SETTLEMENT_FNS
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == SETTLEMENT_FNS
    assert set(snap["definers"]) - set(before["definers"]) == SETTLEMENT_DEFINERS
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"{t}.{t}_append_only{suffix}" for t in SETTLEMENT_TABLES for suffix in ("", "_truncate")}
    assert all(snap["runtime_rights"][t] == [] for t in (*SETTLEMENT_TABLES, "ledger_settlement_policy"))
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in SETTLEMENT_FNS} == before[k], k
    assert snap["fn_acls"]["ledger_settlement_import"] == ["hyperchat_app"] and snap["roles"] == before["roles"]
    assert found(at(SETTLEMENT_HEAD), SETTLEMENT_HEAD) == []


STEPUP_ACTIVATE_HEAD = "0095"  # P4 administrator MFA enforcement activation (owner-only, no payment object)
FIXTURE_STEPUP_ACTIVATE = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{STEPUP_ACTIVATE_HEAD}.json"))
                                     .read_text(encoding="utf-8"))


def test_the_stepup_activation_head_moves_no_payment_expectation():
    """Head 0095 (public.stepup_enforcement_activate, owner-only): no payment object, pin, trigger, grant or role
    changes, so its expectations are the preceding head's exactly (head-agnostic); pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(STEPUP_ACTIVATE_HEAD))
    assert list(FIXTURE_STEPUP_ACTIVATE["heads"]) == [STEPUP_ACTIVATE_HEAD]
    assert snapshot.digest(snap) == FIXTURE_STEPUP_ACTIVATE["heads"][STEPUP_ACTIVATE_HEAD]
    assert snap == FIXTURE_STEPUP_ACTIVATE["snapshots"][FIXTURE_STEPUP_ACTIVATE["heads"][STEPUP_ACTIVATE_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, STEPUP_ACTIVATE_HEAD) == FIXTURE_STEPUP_ACTIVATE["behaviours"][
        FIXTURE_STEPUP_ACTIVATE["behaviour_heads"][STEPUP_ACTIVATE_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(STEPUP_ACTIVATE_HEAD) - 1]))
    assert found(at(STEPUP_ACTIVATE_HEAD), STEPUP_ACTIVATE_HEAD) == []


STRIPE_SWITCH_HEAD = "0096"  # M-LB1, the Stripe poster behind the owner's switch
FIXTURE_STRIPE_SWITCH = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{STRIPE_SWITCH_HEAD}.json"))
                                   .read_text(encoding="utf-8"))
STRIPE_SWITCH_FNS = {"ledger_set_stripe_posting", "ledger_post_stripe_pending_gated"}


def test_the_stripe_switch_head_adds_its_switch_writer_and_gated_walker_and_repins_nothing():
    """Head 0096: two new definers (the owner-only writer and the poster's gated walker), the owner-only append-only
    switch table with its trigger pair; 0083's walker keeps EXECUTE hyperchat_ledger only and every other expectation is
    the preceding head's (head-agnostic)."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(STRIPE_SWITCH_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(STRIPE_SWITCH_HEAD))
    assert list(FIXTURE_STRIPE_SWITCH["heads"]) == [STRIPE_SWITCH_HEAD]
    assert snapshot.digest(snap) == FIXTURE_STRIPE_SWITCH["heads"][STRIPE_SWITCH_HEAD]
    assert snap == FIXTURE_STRIPE_SWITCH["snapshots"][FIXTURE_STRIPE_SWITCH["heads"][STRIPE_SWITCH_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, STRIPE_SWITCH_HEAD) == FIXTURE_STRIPE_SWITCH["behaviours"][
        FIXTURE_STRIPE_SWITCH["behaviour_heads"][STRIPE_SWITCH_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == STRIPE_SWITCH_FNS
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == STRIPE_SWITCH_FNS
    assert set(snap["definers"]) - set(before["definers"]) == STRIPE_SWITCH_FNS
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"ledger_stripe_posting_switch.ledger_stripe_posting_switch_append_only{s}" for s in ("", "_truncate")}
    assert snap["fn_acls"]["ledger_post_stripe_pending_gated"] == ["hyperchat_ledger_poster"]
    assert snap["fn_acls"]["ledger_set_stripe_posting"] == []
    assert snap["fn_acls"]["ledger_post_stripe_pending"] == ["hyperchat_ledger"]  # 0083's ungated walker: unchanged
    assert snap["runtime_rights"]["ledger_stripe_posting_switch"] == []
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in STRIPE_SWITCH_FNS} == before[k], k
    assert snap["roles"] == before["roles"]
    assert found(at(STRIPE_SWITCH_HEAD), STRIPE_SWITCH_HEAD) == []
EXPORT_HEAD = "0097"  # payout path PR-B, export only
FIXTURE_EXPORT = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{EXPORT_HEAD}.json")).read_text(
    encoding="utf-8"))
EXPORT_TABLES = ("ledger_payout_exports", "ledger_payout_export_deliveries")
EXPORT_FN = "ledger_payout_export_batch"
BLOCK_FN = "ledger_payout_batch_payment_block"  # owner-only: W4's gate and blocks, read by every step
EXPORT_REPLACED = {"ledger_payout_batch_problem", "ledger_payout_batch_approve", "ledger_payout_manifest_build",
                   "ledger_payout_batch_reject", "ledger_payout_walk_prepare", "ledger_payout_batch_close"}
FENCE_FNS = {"ledger_payout_lock", "payout_source_fence"}  # L2 (owner 12-13): owner-only, no runtime EXECUTE
FENCED = ("donation_accounting_evaluations", "donation_reversals", "donations", "ledger_adjustments", "ledger_entries",
          "ledger_payout_instruction_voids", "ledger_payout_instructions", "ledger_payout_rules",
          "payment_accounting_state", "payment_evidence_mismatch_resolutions", "payment_integrity_events",
          "payment_monitor_runs", "payment_reversal_monitor_runs", "payment_webhook_events", "stripe_charge_snapshots",
          "stripe_reconciler_findings", "stripe_reconciler_resolutions")


def test_the_export_head_adds_two_tables_one_definer_and_the_fence_and_replaces_only_the_six_batch_functions():
    """Head 0097: two catalog-only append-only tables, one app definer, the batch check in its two-argument form, five
    0090 functions re-rendered (the payout lock through the helper; the close applies 0084's blocks), and the L2 fence:
    the owner-only lock helper and trigger function, and one statement trigger on each source table. Every other
    function, pin, trigger and ACL is the batches head's exactly."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(EXPORT_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(EXPORT_HEAD))
    assert list(FIXTURE_EXPORT["heads"]) == [EXPORT_HEAD]
    assert snapshot.digest(snap) == FIXTURE_EXPORT["heads"][EXPORT_HEAD]
    assert snap == FIXTURE_EXPORT["snapshots"][FIXTURE_EXPORT["heads"][EXPORT_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, EXPORT_HEAD) == FIXTURE_EXPORT["behaviours"][
        FIXTURE_EXPORT["behaviour_heads"][EXPORT_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == {EXPORT_FN, BLOCK_FN} | FENCE_FNS
    assert set(snap["definers"]) - set(before["definers"]) == {EXPORT_FN}
    assert snap["functions"]["ledger_payout_batch_problem"]["args"] == "p_batch bigint, p_for text"
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"{t}.{t}_append_only{x}" for t in EXPORT_TABLES for x in ("", "_truncate")} | {
        f"{t}.{t}_payout_fence" for t in FENCED}
    assert {snap["triggers"][f"{t}.{t}_payout_fence"][0] for t in FENCED} == {"payout_source_fence"}
    assert set(before["triggers"]) <= set(snap["triggers"])
    assert snap["no_data_relations"] == sorted({*before["no_data_relations"], *EXPORT_TABLES})
    changed = {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)}
    assert changed == EXPORT_REPLACED | {EXPORT_FN, BLOCK_FN} | FENCE_FNS  # exactly these pins moved
    assert all(not snap["fn_acls"][n] for n in FENCE_FNS)
    moved = {"functions": {"ledger_payout_batch_problem", EXPORT_FN, BLOCK_FN} | FENCE_FNS,
             "fn_acls": {EXPORT_FN, BLOCK_FN} | FENCE_FNS,
             "pins": EXPORT_REPLACED | {EXPORT_FN, BLOCK_FN} | FENCE_FNS}  # re-rendered headers and ACLs do not move
    for k, names in moved.items():
        assert {n: v for n, v in snap[k].items() if n not in names} ==             {n: v for n, v in before[k].items() if n not in names}, k
    assert snap["roles"] == before["roles"]
    assert found(at(EXPORT_HEAD), EXPORT_HEAD) == []


FX_SETTLEMENT_HEAD = "0098"  # A1 core, settlement FX records
FIXTURE_FX_SETTLEMENT = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{FX_SETTLEMENT_HEAD}.json"))
                                   .read_text(encoding="utf-8"))
FX_SETTLEMENT_FNS = {"ledger_fx_settle", "ledger_fx_settle_pending"}


def test_the_fx_settlement_head_adds_its_two_owner_only_writers_and_record_table_and_repins_only_the_unsettled_reader():
    """Head 0098 (A1): two owner-only definers (no non-owner EXECUTE), the append-only record table with its trigger
    pair (readonly SELECT, no runtime right) and ledger_fx_unsettled re-pinned (the K2 re-render, same signature and
    ACL); every other expectation is the preceding head's (head-agnostic)."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(FX_SETTLEMENT_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(FX_SETTLEMENT_HEAD))
    assert list(FIXTURE_FX_SETTLEMENT["heads"]) == [FX_SETTLEMENT_HEAD]
    assert snapshot.digest(snap) == FIXTURE_FX_SETTLEMENT["heads"][FX_SETTLEMENT_HEAD]
    assert snap == FIXTURE_FX_SETTLEMENT["snapshots"][FIXTURE_FX_SETTLEMENT["heads"][FX_SETTLEMENT_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, FX_SETTLEMENT_HEAD) == FIXTURE_FX_SETTLEMENT["behaviours"][
        FIXTURE_FX_SETTLEMENT["behaviour_heads"][FX_SETTLEMENT_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == FX_SETTLEMENT_FNS
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == FX_SETTLEMENT_FNS | {
        "ledger_fx_unsettled"}
    assert set(snap["definers"]) - set(before["definers"]) == FX_SETTLEMENT_FNS
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"ledger_fx_settlements.ledger_fx_settlements_append_only{s}" for s in ("", "_truncate")}
    assert snap["runtime_rights"]["ledger_fx_settlements"] == []
    assert all(snap["fn_acls"][n] == [] for n in (*FX_SETTLEMENT_FNS, "ledger_fx_unsettled"))
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in FX_SETTLEMENT_FNS} == before[k], k
    assert snap["roles"] == before["roles"]
    assert found(at(FX_SETTLEMENT_HEAD), FX_SETTLEMENT_HEAD) == []


REASONS_HEAD = "0100"  # the admin summary's payout-block reasons (read only)
FIXTURE_REASONS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{REASONS_HEAD}.json"))
                             .read_text(encoding="utf-8"))


def test_the_payout_block_reasons_head_repins_only_the_summary():
    """Head 0100 (two read-only admin readers re-rendered, same signatures and ACL): the summary's body is pinned again;
    every other expectation is the preceding head's exactly; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(REASONS_HEAD))
    assert list(FIXTURE_REASONS["heads"]) == [REASONS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_REASONS["heads"][REASONS_HEAD]
    assert snap == FIXTURE_REASONS["snapshots"][FIXTURE_REASONS["heads"][REASONS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, REASONS_HEAD) == FIXTURE_REASONS["behaviours"][
        FIXTURE_REASONS["behaviour_heads"][REASONS_HEAD]]
    before = snapshot.canonical(after_fields(heads[heads.index(REASONS_HEAD) - 1]))
    assert snap["pins"].pop("ledger_admin_summary") != before["pins"].pop("ledger_admin_summary") and snap == before
    assert found(at(REASONS_HEAD), REASONS_HEAD) == []


RESERVE_HEAD = "0101"  # platform reserve records
FIXTURE_RESERVE = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{RESERVE_HEAD}.json"))
                             .read_text(encoding="utf-8"))
RESERVE_TABLES = ("ledger_platform_reserve_limits", "ledger_platform_reserve_movements")
RESERVE_FNS = {"ledger_platform_reserve_limits_set", "ledger_platform_reserve_record",
               "ledger_platform_reserve_position"}


def test_the_platform_reserve_head_adds_its_tables_and_owner_only_functions_and_changes_nothing_else():
    """Head 0101: two append-only tables (readonly SELECT, no runtime right) and three functions without any non-owner
    EXECUTE, none a definer; every other expectation is the preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(RESERVE_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(RESERVE_HEAD))
    assert list(FIXTURE_RESERVE["heads"]) == [RESERVE_HEAD]
    assert snapshot.digest(snap) == FIXTURE_RESERVE["heads"][RESERVE_HEAD]
    assert snap == FIXTURE_RESERVE["snapshots"][FIXTURE_RESERVE["heads"][RESERVE_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, RESERVE_HEAD) == FIXTURE_RESERVE["behaviours"][
        FIXTURE_RESERVE["behaviour_heads"][RESERVE_HEAD]]
    for k in ("functions", "pins", "fn_acls"):
        assert set(snap[k]) - set(before[k]) == RESERVE_FNS, k
        assert {n: v for n, v in snap[k].items() if n not in RESERVE_FNS} == before[k], k
    assert all(snap["fn_acls"][n] == [] for n in RESERVE_FNS)
    triggers = {f"{t}.{t}_append_only{s}" for t in RESERVE_TABLES for s in ("", "_truncate")}
    assert set(snap["triggers"]) - set(before["triggers"]) == triggers
    assert {n: v for n, v in snap["triggers"].items() if n not in triggers} == before["triggers"]
    assert all(snap["runtime_rights"][t] == [] for t in RESERVE_TABLES)
    assert snap["definers"] == before["definers"] and snap["roles"] == before["roles"]
    assert found(at(RESERVE_HEAD), RESERVE_HEAD) == []


FEE_HEAD = "0102"  # creator fee hardening
FIXTURE_FEE = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{FEE_HEAD}.json")).read_text(encoding="utf-8"))


def test_the_fee_hardening_head_re_pins_the_rate_definer_and_adds_one_reader_only():
    """Head 0102: ledger_creator_rate_set gets a new body (same signature and ACL) and ledger_admin_creator_rates
    joins as a hyperchat_app-only definer; every other expectation is the preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(FEE_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(FEE_HEAD))
    assert list(FIXTURE_FEE["heads"]) == [FEE_HEAD]
    assert snapshot.digest(snap) == FIXTURE_FEE["heads"][FEE_HEAD]
    assert snap == FIXTURE_FEE["snapshots"][FIXTURE_FEE["heads"][FEE_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, FEE_HEAD) == FIXTURE_FEE["behaviours"][
        FIXTURE_FEE["behaviour_heads"][FEE_HEAD]]
    reader, setter = "ledger_admin_creator_rates", "ledger_creator_rate_set"
    for k in ("functions", "pins", "fn_acls"):
        assert set(snap[k]) - set(before[k]) == {reader}, k
        assert {n for n in before[k] if snap[k][n] != before[k][n]} == ({setter} if k == "pins" else set()), k
    assert snap["fn_acls"][reader] == snap["fn_acls"][setter] == ["hyperchat_app"]
    assert set(snap["definers"]) - set(before["definers"]) == {reader}
    assert all(snap[k] == before[k] for k in ("triggers", "runtime_rights", "roles"))
    assert found(at(FEE_HEAD), FEE_HEAD) == []


REPORTS_HEAD = "0151"  # monthly reports and agency statements (Q-13)
FIXTURE_REPORTS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{REPORTS_HEAD}.json"))
                             .read_text(encoding="utf-8"))


def test_the_monthly_reports_head_moves_no_payment_expectation():
    """Head 0151 (reports, information only): none of its objects is a PAY-15 payment object; its expectations are the
    preceding head's exactly; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(REPORTS_HEAD))
    assert list(FIXTURE_REPORTS["heads"]) == [REPORTS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_REPORTS["heads"][REPORTS_HEAD]
    assert snap == FIXTURE_REPORTS["snapshots"][FIXTURE_REPORTS["heads"][REPORTS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, REPORTS_HEAD) == FIXTURE_REPORTS["behaviours"][
        FIXTURE_REPORTS["behaviour_heads"][REPORTS_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(REPORTS_HEAD) - 1]))
    assert found(at(REPORTS_HEAD), REPORTS_HEAD) == []


COUNTRIES_HEAD = "0103"  # Partner Program international agency support
FIXTURE_COUNTRIES = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{COUNTRIES_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_payout_countries_head_moves_no_payment_expectation():
    """Head 0103 (Partner item 14, fail-closed): new partner tables, triggers and a reader only, none a payment object;
    its expectations are the preceding head's exactly (head-agnostic)."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(COUNTRIES_HEAD))
    assert list(FIXTURE_COUNTRIES["heads"]) == [COUNTRIES_HEAD]
    assert snapshot.digest(snap) == FIXTURE_COUNTRIES["heads"][COUNTRIES_HEAD]
    assert snap == FIXTURE_COUNTRIES["snapshots"][FIXTURE_COUNTRIES["heads"][COUNTRIES_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, COUNTRIES_HEAD) == FIXTURE_COUNTRIES["behaviours"][
        FIXTURE_COUNTRIES["behaviour_heads"][COUNTRIES_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(COUNTRIES_HEAD) - 1]))
    assert found(at(COUNTRIES_HEAD), COUNTRIES_HEAD) == []


VERIFICATION_HEAD = "0104"  # Partner Program G7: agency verification and affiliation activation
FIXTURE_VERIFICATION = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{VERIFICATION_HEAD}.json")
                                   ).read_text(encoding="utf-8"))


def test_the_agency_verification_head_moves_no_payment_expectation():
    """Head 0104 (G7, fail-closed): partner tables, definers and step-up actions only, none a payment object; its
    expectations are the preceding head's exactly (head-agnostic)."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(VERIFICATION_HEAD))
    assert list(FIXTURE_VERIFICATION["heads"]) == [VERIFICATION_HEAD]
    assert snapshot.digest(snap) == FIXTURE_VERIFICATION["heads"][VERIFICATION_HEAD]
    assert snap == FIXTURE_VERIFICATION["snapshots"][FIXTURE_VERIFICATION["heads"][VERIFICATION_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, VERIFICATION_HEAD) == FIXTURE_VERIFICATION["behaviours"][
        FIXTURE_VERIFICATION["behaviour_heads"][VERIFICATION_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(VERIFICATION_HEAD) - 1]))
    assert found(at(VERIFICATION_HEAD), VERIFICATION_HEAD) == []


ELIGIBILITY_HEAD = "0105"  # Partner Program G2: the funds-control eligibility writer
FIXTURE_ELIGIBILITY = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{ELIGIBILITY_HEAD}.json")
                                  ).read_text(encoding="utf-8"))


def test_the_agency_eligibility_head_moves_no_payment_expectation():
    """Head 0105 (G2, fail-closed): a partner switch table, a seam and the eligibility writer, none a payment object;
    its expectations are the agency verification head's exactly."""
    snap = snapshot.canonical(after_fields(ELIGIBILITY_HEAD))
    assert list(FIXTURE_ELIGIBILITY["heads"]) == [ELIGIBILITY_HEAD]
    assert snapshot.digest(snap) == FIXTURE_ELIGIBILITY["heads"][ELIGIBILITY_HEAD]
    assert snap == FIXTURE_ELIGIBILITY["snapshots"][FIXTURE_ELIGIBILITY["heads"][ELIGIBILITY_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, ELIGIBILITY_HEAD) == FIXTURE_ELIGIBILITY["behaviours"][
        FIXTURE_ELIGIBILITY["behaviour_heads"][ELIGIBILITY_HEAD]]
    assert snap == snapshot.canonical(after_fields(VERIFICATION_HEAD))
    assert found(at(ELIGIBILITY_HEAD), ELIGIBILITY_HEAD) == []


PAYMENTS_HEAD = "0106"  # Partner Program item 12: agency payment records
FIXTURE_PAYMENTS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{PAYMENTS_HEAD}.json")
                               ).read_text(encoding="utf-8"))


def test_the_agency_payments_head_moves_no_payment_expectation():
    """Head 0106 (Partner item 12, fail-closed): agency invoice payment records only, none a PAY-15 payment object;
    its expectations are the eligibility head's exactly."""
    snap = snapshot.canonical(after_fields(PAYMENTS_HEAD))
    assert list(FIXTURE_PAYMENTS["heads"]) == [PAYMENTS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_PAYMENTS["heads"][PAYMENTS_HEAD]
    assert snap == FIXTURE_PAYMENTS["snapshots"][FIXTURE_PAYMENTS["heads"][PAYMENTS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, PAYMENTS_HEAD) == FIXTURE_PAYMENTS["behaviours"][
        FIXTURE_PAYMENTS["behaviour_heads"][PAYMENTS_HEAD]]
    assert snap == snapshot.canonical(after_fields(ELIGIBILITY_HEAD))
    assert found(at(PAYMENTS_HEAD), PAYMENTS_HEAD) == []


ALERT_HEAD = "0107"  # ALERT-1, alert delivery reliability
FIXTURE_ALERT = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{ALERT_HEAD}.json")).read_text(encoding="utf-8"))
ALERT_FNS = {"alert_channel_result", "system_alert_claim_batch", "system_alert_batch_delivered",
             "system_alert_acknowledge", "alert_delivery_health", "system_alert_delivery_status",
             "alert_next_attempt_at", "system_alert_channel_wait"}
ALERT_REPLACED = {"system_alert_claim", "system_alert_delivered", "system_alert_rearm", "payment_launch_readiness"}


def test_the_alert_delivery_head_adds_its_eight_functions_and_state_row_and_replaces_four_bodies():
    """Head 0107: every other expectation is the preceding head's (head-agnostic); the state table is the owner's
    alone, and only the delivery role can claim or confirm."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(ALERT_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(ALERT_HEAD))
    assert list(FIXTURE_ALERT["heads"]) == [ALERT_HEAD] and snapshot.digest(snap) == FIXTURE_ALERT["heads"][ALERT_HEAD]
    assert snap == FIXTURE_ALERT["snapshots"][FIXTURE_ALERT["heads"][ALERT_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, ALERT_HEAD) == FIXTURE_ALERT["behaviours"][
        FIXTURE_ALERT["behaviour_heads"][ALERT_HEAD]]
    assert set(snap["functions"]) - set(before["functions"]) == ALERT_FNS
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == ALERT_FNS | ALERT_REPLACED
    assert set(snap["definers"]) - set(before["definers"]) == ALERT_FNS - {"alert_channel_result",
                                                                          "system_alert_acknowledge",
                                                                          "system_alert_delivery_status"}
    assert {n: v for n, v in snap["fn_acls"].items() if n not in ALERT_FNS} == before["fn_acls"]
    assert snap["fn_acls"]["system_alert_acknowledge"] == snap["fn_acls"]["alert_channel_result"] == []
    assert snap["runtime_rights"]["alert_delivery_state"] == [] and snap["roles"] == before["roles"]
    assert snap["triggers"] == before["triggers"] and found(at(ALERT_HEAD), ALERT_HEAD) == []


CLASSIFICATION_HEAD = "0108"  # OBS-2, agency classification
FIXTURE_CLASSIFICATION = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{CLASSIFICATION_HEAD}.json"))
                                    .read_text(encoding="utf-8"))


def test_the_agency_classification_head_moves_no_payment_expectation():
    """Head 0108: a partner column, its history and one definer. Its expectations are the preceding head's exactly."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(CLASSIFICATION_HEAD))
    assert list(FIXTURE_CLASSIFICATION["heads"]) == [CLASSIFICATION_HEAD]
    assert snapshot.digest(snap) == FIXTURE_CLASSIFICATION["heads"][CLASSIFICATION_HEAD]
    assert snap == FIXTURE_CLASSIFICATION["snapshots"][FIXTURE_CLASSIFICATION["heads"][CLASSIFICATION_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, CLASSIFICATION_HEAD) == FIXTURE_CLASSIFICATION["behaviours"][
        FIXTURE_CLASSIFICATION["behaviour_heads"][CLASSIFICATION_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(CLASSIFICATION_HEAD) - 1]))
    assert found(at(CLASSIFICATION_HEAD), CLASSIFICATION_HEAD) == []


GP07_HEAD = "0109"  # GP-07 creator gateway preference
FIXTURE_GP07 = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{GP07_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_gateway_preference_head_moves_no_payment_expectation():
    """Head 0109: one streamers column only; its expectations are the preceding head's exactly."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(GP07_HEAD))
    assert list(FIXTURE_GP07["heads"]) == [GP07_HEAD]
    assert snapshot.digest(snap) == FIXTURE_GP07["heads"][GP07_HEAD]
    assert snap == FIXTURE_GP07["snapshots"][FIXTURE_GP07["heads"][GP07_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, GP07_HEAD) == FIXTURE_GP07["behaviours"][
        FIXTURE_GP07["behaviour_heads"][GP07_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(GP07_HEAD) - 1]))
    assert found(at(GP07_HEAD), GP07_HEAD) == []
CREATOR_CLASSES_HEAD = "0110"  # Q-65, creator classification
FIXTURE_CREATOR_CLASSES = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{CREATOR_CLASSES_HEAD}.json"))
                                    .read_text(encoding="utf-8"))


def test_the_creator_classification_head_moves_no_payment_expectation():
    """Head 0110: a history table and one definer. Its expectations are the preceding head's exactly."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(CREATOR_CLASSES_HEAD))
    assert list(FIXTURE_CREATOR_CLASSES["heads"]) == [CREATOR_CLASSES_HEAD]
    assert snapshot.digest(snap) == FIXTURE_CREATOR_CLASSES["heads"][CREATOR_CLASSES_HEAD]
    assert snap == FIXTURE_CREATOR_CLASSES["snapshots"][FIXTURE_CREATOR_CLASSES["heads"][CREATOR_CLASSES_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, CREATOR_CLASSES_HEAD) == FIXTURE_CREATOR_CLASSES["behaviours"][
        FIXTURE_CREATOR_CLASSES["behaviour_heads"][CREATOR_CLASSES_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(CREATOR_CLASSES_HEAD) - 1]))
    assert found(at(CREATOR_CLASSES_HEAD), CREATOR_CLASSES_HEAD) == []


PAYABLE_HEAD = "0111"  # payable balance read
FIXTURE_PAYABLE = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{PAYABLE_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_payable_read_head_gives_the_read_only_role_two_functions_and_changes_nothing_else():
    """Head 0111: hyperchat_readonly joins the ACL of the figures and of the rounding rule; every other expectation is
    the preceding head's, and a missing or a further grantee is a finding."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(PAYABLE_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(PAYABLE_HEAD))
    assert list(FIXTURE_PAYABLE["heads"]) == [PAYABLE_HEAD]
    assert snapshot.digest(snap) == FIXTURE_PAYABLE["heads"][PAYABLE_HEAD]
    assert snap == FIXTURE_PAYABLE["snapshots"][FIXTURE_PAYABLE["heads"][PAYABLE_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, PAYABLE_HEAD) == FIXTURE_PAYABLE["behaviours"][
        FIXTURE_PAYABLE["behaviour_heads"][PAYABLE_HEAD]]
    changed = {n: snap["fn_acls"][n] for n in snap["fn_acls"] if snap["fn_acls"][n] != before["fn_acls"][n]}
    assert changed == {"ledger_payout_figures": ["hyperchat_readonly"], "ledger_rule_tds": ["hyperchat_readonly"]}
    assert all(before["fn_acls"][n] == [] for n in changed)
    assert {k: v for k, v in snap.items() if k != "fn_acls"} == {k: v for k, v in before.items() if k != "fn_acls"}
    assert found(at(PAYABLE_HEAD), PAYABLE_HEAD) == []


EMAIL_HEAD = "0112"  # stored transactional emails
FIXTURE_EMAIL = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{EMAIL_HEAD}.json")).read_text(encoding="utf-8"))


def test_the_email_delivery_head_moves_no_payment_expectation():
    """Head 0112: two email tables and their definers. Its expectations are the preceding head's exactly."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(EMAIL_HEAD))
    assert list(FIXTURE_EMAIL["heads"]) == [EMAIL_HEAD]
    assert snapshot.digest(snap) == FIXTURE_EMAIL["heads"][EMAIL_HEAD]
    assert snap == FIXTURE_EMAIL["snapshots"][FIXTURE_EMAIL["heads"][EMAIL_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, EMAIL_HEAD) == FIXTURE_EMAIL["behaviours"][
        FIXTURE_EMAIL["behaviour_heads"][EMAIL_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(EMAIL_HEAD) - 1]))
    assert found(at(EMAIL_HEAD), EMAIL_HEAD) == []


COMMISSION_RELEASE_HEAD = "0113"  # administrators' commission releases
FIXTURE_COMMISSION_RELEASE = json.loads((Path(__file__).with_name(
    f"verify_head_snapshot_{COMMISSION_RELEASE_HEAD}.json")).read_text(encoding="utf-8"))


def test_the_commission_release_head_moves_no_payment_expectation():
    """Head 0113: one release table and two definers. Its expectations are the preceding head's exactly."""
    head, fixture = COMMISSION_RELEASE_HEAD, FIXTURE_COMMISSION_RELEASE
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(head))
    assert list(fixture["heads"]) == [head]
    assert snapshot.digest(snap) == fixture["heads"][head]
    assert snap == fixture["snapshots"][fixture["heads"][head]]
    assert snapshot.behaviour(i10_problems, snap, head) == fixture["behaviours"][fixture["behaviour_heads"][head]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(head) - 1]))
    assert found(at(head), head) == []


ACCOUNT_HISTORY_HEAD = "0114"  # the admin account history
FIXTURE_ACCOUNT_HISTORY = json.loads((Path(__file__).with_name(
    f"verify_head_snapshot_{ACCOUNT_HISTORY_HEAD}.json")).read_text(encoding="utf-8"))


HISTORY, HISTORY_FN = "hyperchat_history", "admin_closed_history"
HISTORY_EDGE = f"role_edge:{verify.OWNER}->{HISTORY}"


def test_the_account_history_head_adds_only_its_reader_its_function_and_the_one_membership():
    """Head 0114 (owner decision Q-87): the reader role, its function, its columns and its membership. Every other
    expectation is the preceding head's, and no earlier head has a membership beside owner -> migrator."""
    head, fixture = ACCOUNT_HISTORY_HEAD, FIXTURE_ACCOUNT_HISTORY
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(head))
    assert list(fixture["heads"]) == [head]
    assert snapshot.digest(snap) == fixture["heads"][head]
    assert snap == fixture["snapshots"][fixture["heads"][head]]
    assert snapshot.behaviour(i10_problems, snap, head) == fixture["behaviours"][fixture["behaviour_heads"][head]]
    before = snapshot.canonical(after_fields(heads[heads.index(head) - 1]))
    assert {k for k in snap if snap[k] != before.get(k)} == {
        "functions", "pins", "definers", "fn_acls", "roles", "schema_usage", "column_acl", "memberships", "holdings", "owners"}
    assert {n: r for n, r in snap["roles"].items() if n not in before["roles"]} == {
        HISTORY: {"login": False, "inherit": False}}
    assert set(snap["functions"]) - set(before["functions"]) == {HISTORY_FN} and snap["fn_acls"][HISTORY_FN] == ["hyperchat_app"]
    assert {tuple(e) for e in snap["column_acl"]} - {tuple(e) for e in before["column_acl"]} == {
        (t, c, HISTORY, "SELECT") for t, cols in verify._HISTORY_PAYMENT.items() for c in cols}
    assert snap["memberships"] == [[verify.OWNER, HISTORY]] and snap["owners"] == {HISTORY_FN: HISTORY}
    assert found(at(head), head) == []
    for h in heads:
        x = head_expectations(h)
        assert (x.memberships == {(verify.OWNER, HISTORY)}) == (h >= head) and bool(x.holdings) == (h >= head), h


def _history_columns_of_the_migration() -> dict:
    statements, _ = _head_inputs(ACCOUNT_HISTORY_HEAD)
    made = [m.groups() for s in statements if (m := re.fullmatch(
        rf"GRANT SELECT \(([^)]*)\) ON public\.(\w+) TO {HISTORY}", s))]
    return {table: tuple(cols.split(", ")) for cols, table in made}


def test_the_verifier_lists_the_columns_the_migration_grants_and_none_names_an_amount():
    granted = _history_columns_of_the_migration()
    assert granted == verify.HISTORY_COLUMNS and len(granted) == 13
    assert {c for cols in granted.values() for c in cols} == {
        "created_at", "imported_at", "entered_at", "requested_at", "recorded_at", "resolved_at", "at",  # times
        "actor_user_id", "imported_by", "requested_by", "reviewer_user_id", "streamer_id",  # ids of people
        "event", "auto_activation"}  # the fixed codes of two non-payment tables


def _edge(cat, member, role, admin=False, inherit=False, set_=True):
    oid = {r["name"]: r["oid"] for r in cat["roles"]}
    return {"member": oid[member], "role": oid[role], "admin_option": admin, "inherit_option": inherit, "set_option": set_}


def _without_edge(cat):
    oid = next(r["oid"] for r in cat["roles"] if r["name"] == HISTORY)
    cat["members"] = [m for m in cat["members"] if m["role"] != oid]
    return cat


@pytest.mark.parametrize("head", [h for h in verify.EXPECTED_HEADS if h < ACCOUNT_HISTORY_HEAD])
def test_before_0114_the_membership_is_refused_even_with_the_right_options(head):
    """roles.sql is cluster-wide and runs first: the role itself is tolerated early (holding nothing), the edge is not."""
    cat = at(head)
    cat["roles"].append({**next(r for r in at(ACCOUNT_HISTORY_HEAD)["roles"] if r["name"] == HISTORY), "oid": 17900})
    assert found(cat, head) == []
    cat["members"].append(_edge(cat, verify.OWNER, HISTORY))
    assert found(cat, head) == [HISTORY_EDGE]


@pytest.mark.parametrize("options", [{"admin": True}, {"inherit": True}, {"set_": False}, {"inherit": None, "set_": None}])
def test_at_0114_the_membership_needs_exactly_its_options(options):
    cat = _without_edge(at(ACCOUNT_HISTORY_HEAD))
    assert found(cat, ACCOUNT_HISTORY_HEAD) == [f"role_edge_missing:{verify.OWNER}->{HISTORY}"]
    cat["members"].append(_edge(cat, verify.OWNER, HISTORY, **options))
    assert found(cat, ACCOUNT_HISTORY_HEAD) == [HISTORY_EDGE]


@pytest.mark.parametrize("member, role", [
    *((r, HISTORY) for r in (*verify.RUNTIME_ROLES, "hyperchat_migrator", "hyperchat_ledger", "hyperchat_settle")),
    (HISTORY, verify.OWNER), (HISTORY, "hyperchat_app"), (verify.OWNER, "hyperchat_app")])
def test_every_other_membership_is_still_refused_at_0114(member, role):
    cat = at(ACCOUNT_HISTORY_HEAD)
    cat["members"].append(_edge(cat, member, role))
    assert f"role_edge:{member}->{role}" in found(cat, ACCOUNT_HISTORY_HEAD)


def test_before_postgresql_16_the_membership_cannot_be_limited_and_is_refused():
    assert found(at(ACCOUNT_HISTORY_HEAD, 150000), ACCOUNT_HISTORY_HEAD, 150000) == [HISTORY_EDGE]


def test_only_the_approved_membership_can_be_registered(monkeypatch):
    """Q-87 approves one exception: a second one fails at import until the owner approves it."""
    bad = {**verify.HEAD_DELTAS, "9999": _delta("x", memberships=frozenset({("hyperchat_owner", "hyperchat_ledger")}))}
    with pytest.raises(AssertionError):
        verify._check_registry(bad)
    assert verify.APPROVED_MEMBERSHIPS == {(verify.OWNER, HISTORY)}


def test_a_role_may_hold_create_on_the_schema_only_between_its_own_grant_and_revoke():
    usage, give, take = (f"GRANT USAGE ON SCHEMA public TO {HISTORY}", f"GRANT CREATE ON SCHEMA public TO {HISTORY}",
                         f"REVOKE CREATE ON SCHEMA public FROM {HISTORY}")
    delta = verify.HEAD_DELTAS[ACCOUNT_HISTORY_HEAD]
    assert schema_usage_problems([usage, give, take], delta) == []
    for bad in ([usage, give], [usage, take, give], [usage, give, take, give], [usage, give, take.replace(HISTORY, "hyperchat_app")],
                [usage, f"DO $$ BEGIN {give}; END $$", take], [usage, *(s.replace(HISTORY, "hyperchat_app") for s in (give, take))]):
        assert schema_usage_problems(bad, delta), bad
    assert schema_usage_problems([give, take], verify.HEAD_DELTAS["0099"])  # a head that gives no role a function
    # Q-89 approves it for this role and this schema at 0114, the owner's approval of 2026-12-26 for this role and this
    # function at 0150 (upgrade and downgrade), the owner's of 2026-12-23 at 0156: no other head may name a function owner
    assert {(h, n, r) for h, d in verify.HEAD_DELTAS.items() for n, r in d["owners"].items()} == {
        (h, HISTORY_FN, HISTORY) for h in (ACCOUNT_HISTORY_HEAD, RESERVES_HEAD, CONTROLS_HEAD)}
    assert {p.name[:4] for p in VERSIONS_DIR.glob("*.py") if re.search(r"\bCREATE ON SCHEMA\b", p.read_text(encoding="utf-8"))
            } == {ACCOUNT_HISTORY_HEAD, RESERVES_HEAD, CONTROLS_HEAD}
    assert schema_usage_problems([usage, give.replace("public", "zz"), take.replace("public", "zz")], delta)
    statements, _ = _head_inputs(ACCOUNT_HISTORY_HEAD)  # the migration itself
    assert [s for s in statements if "CREATE ON SCHEMA" in s] == [give, take]
    for _, both in _both_directions(RESERVES_HEAD):  # between the two: that one function, as that role
        assert [s for s in both if "CREATE ON SCHEMA" in s] == [give, take]
        inside = both[both.index(give) + 1:both.index(take)]
        rights = [s for s in statements if s.startswith(("REVOKE ALL ON FUNCTION", "GRANT EXECUTE ON FUNCTION")) and HISTORY_FN in s]
        assert len(rights) == 2  # 0114's own two
        assert [*inside[:2], *inside[3:]] == [
            f"SET LOCAL ROLE {HISTORY}", f"DROP FUNCTION public.{HISTORY_FN}(timestamptz, timestamptz)", *rights,
            "SET LOCAL ROLE hyperchat_owner"]
        assert re.findall(r"CREATE (?:OR REPLACE )?\w+ (\S+?)\(", inside[2]) == [f"public.{HISTORY_FN}"]


AGENCY_SESSION_HEAD = "0115"  # a revoked agency session is final
FIXTURE_AGENCY_SESSION = json.loads((Path(__file__).with_name(
    f"verify_head_snapshot_{AGENCY_SESSION_HEAD}.json")).read_text(encoding="utf-8"))


def test_the_agency_session_head_moves_no_payment_expectation():
    """Head 0115: one trigger function's body. Its expectations are the preceding head's exactly."""
    head, fixture = AGENCY_SESSION_HEAD, FIXTURE_AGENCY_SESSION
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(head))
    assert list(fixture["heads"]) == [head]
    assert snapshot.digest(snap) == fixture["heads"][head]
    assert snap == fixture["snapshots"][fixture["heads"][head]]
    assert snapshot.behaviour(i10_problems, snap, head) == fixture["behaviours"][fixture["behaviour_heads"][head]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(head) - 1]))
    assert found(at(head), head) == []


TRANSCRIPTION_HEAD = "0116"  # transcription allowance
FIXTURE_TRANSCRIPTION = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{TRANSCRIPTION_HEAD}.json"))
                                   .read_text(encoding="utf-8"))


def test_the_transcription_head_repins_only_0054s_claim_guard_and_job_enqueue():
    """Head 0116: two replaced bodies. Every other expectation is the preceding head's exactly (head-agnostic)."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(TRANSCRIPTION_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(TRANSCRIPTION_HEAD))
    assert list(FIXTURE_TRANSCRIPTION["heads"]) == [TRANSCRIPTION_HEAD]
    assert snapshot.digest(snap) == FIXTURE_TRANSCRIPTION["heads"][TRANSCRIPTION_HEAD]
    assert snap == FIXTURE_TRANSCRIPTION["snapshots"][FIXTURE_TRANSCRIPTION["heads"][TRANSCRIPTION_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, TRANSCRIPTION_HEAD) == FIXTURE_TRANSCRIPTION["behaviours"][
        FIXTURE_TRANSCRIPTION["behaviour_heads"][TRANSCRIPTION_HEAD]]
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == {"jobs_state_guard", "job_enqueue"}
    assert {k: v for k, v in snap.items() if k != "pins"} == {k: v for k, v in before.items() if k != "pins"}
    assert found(at(TRANSCRIPTION_HEAD), TRANSCRIPTION_HEAD) == []


ACTOR_HEAD = "0117"  # the recorded administrator is the passkey holder
FIXTURE_ACTOR = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{ACTOR_HEAD}.json"))
                           .read_text(encoding="utf-8"))


def test_the_actor_guard_head_moves_no_payment_expectation():
    """Head 0117: step-up, application, KYC and agency objects only; its expectations are the preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(ACTOR_HEAD))
    assert list(FIXTURE_ACTOR["heads"]) == [ACTOR_HEAD]
    assert snapshot.digest(snap) == FIXTURE_ACTOR["heads"][ACTOR_HEAD]
    assert snap == FIXTURE_ACTOR["snapshots"][FIXTURE_ACTOR["heads"][ACTOR_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, ACTOR_HEAD) == FIXTURE_ACTOR["behaviours"][
        FIXTURE_ACTOR["behaviour_heads"][ACTOR_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(ACTOR_HEAD) - 1]))
    assert found(at(ACTOR_HEAD), ACTOR_HEAD) == []


SIGN_IN_HEAD = "0118"  # creator sign-in data only through its own role
FIXTURE_SIGN_IN = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{SIGN_IN_HEAD}.json"))
                           .read_text(encoding="utf-8"))


def test_the_sign_in_data_head_moves_no_payment_expectation():
    """Head 0118: rights on the sign-in tables and one trigger on streamers; its expectations are the preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(SIGN_IN_HEAD))
    assert list(FIXTURE_SIGN_IN["heads"]) == [SIGN_IN_HEAD]
    assert snapshot.digest(snap) == FIXTURE_SIGN_IN["heads"][SIGN_IN_HEAD]
    assert snap == FIXTURE_SIGN_IN["snapshots"][FIXTURE_SIGN_IN["heads"][SIGN_IN_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, SIGN_IN_HEAD) == FIXTURE_SIGN_IN["behaviours"][
        FIXTURE_SIGN_IN["behaviour_heads"][SIGN_IN_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(SIGN_IN_HEAD) - 1]))
    assert found(at(SIGN_IN_HEAD), SIGN_IN_HEAD) == []


PROFILE_HEAD = "0119"  # Partner Program 11.14: the agency profile and contacts
FIXTURE_PROFILE = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{PROFILE_HEAD}.json"))
                             .read_text(encoding="utf-8"))


def test_the_agency_profile_head_moves_no_payment_expectation():
    """Head 0119 (agency profile and contacts): agency records only, none a PAY-15 payment object; its expectations
    are the preceding head's exactly; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(PROFILE_HEAD))
    assert list(FIXTURE_PROFILE["heads"]) == [PROFILE_HEAD]
    assert snapshot.digest(snap) == FIXTURE_PROFILE["heads"][PROFILE_HEAD]
    assert snap == FIXTURE_PROFILE["snapshots"][FIXTURE_PROFILE["heads"][PROFILE_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, PROFILE_HEAD) == FIXTURE_PROFILE["behaviours"][
        FIXTURE_PROFILE["behaviour_heads"][PROFILE_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(PROFILE_HEAD) - 1]))
    assert found(at(PROFILE_HEAD), PROFILE_HEAD) == []


REQUESTS_HEAD = "0120"  # Partner Program 11.16: termination requests
FIXTURE_REQUESTS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{REQUESTS_HEAD}.json"))
                              .read_text(encoding="utf-8"))


def test_the_termination_requests_head_moves_no_payment_expectation():
    """Head 0120 (termination requests): agency records only, none a PAY-15 payment object; its expectations are the
    preceding head's exactly; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(REQUESTS_HEAD))
    assert list(FIXTURE_REQUESTS["heads"]) == [REQUESTS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_REQUESTS["heads"][REQUESTS_HEAD]
    assert snap == FIXTURE_REQUESTS["snapshots"][FIXTURE_REQUESTS["heads"][REQUESTS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, REQUESTS_HEAD) == FIXTURE_REQUESTS["behaviours"][
        FIXTURE_REQUESTS["behaviour_heads"][REQUESTS_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(REQUESTS_HEAD) - 1]))
    assert found(at(REQUESTS_HEAD), REQUESTS_HEAD) == []


OBS_LINKS_HEAD = "0121"  # Q-42: a creator's own OBS links shown again
FIXTURE_OBS_LINKS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{OBS_LINKS_HEAD}.json"))
                               .read_text(encoding="utf-8"))


def test_the_obs_links_head_moves_no_payment_expectation():
    """Head 0121 (OBS links): no PAY-15 payment object; its expectations are the preceding head's exactly; pinned by
    its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(OBS_LINKS_HEAD))
    assert list(FIXTURE_OBS_LINKS["heads"]) == [OBS_LINKS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_OBS_LINKS["heads"][OBS_LINKS_HEAD]
    assert snap == FIXTURE_OBS_LINKS["snapshots"][FIXTURE_OBS_LINKS["heads"][OBS_LINKS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, OBS_LINKS_HEAD) == FIXTURE_OBS_LINKS["behaviours"][
        FIXTURE_OBS_LINKS["behaviour_heads"][OBS_LINKS_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(OBS_LINKS_HEAD) - 1]))
    assert found(at(OBS_LINKS_HEAD), OBS_LINKS_HEAD) == []


FINAL_SHARES_HEAD = "0122"  # Q-10: both shares at the evidenced final rate
FIXTURE_FINAL_SHARES = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{FINAL_SHARES_HEAD}.json"))
                                  .read_text(encoding="utf-8"))
FINAL_SHARES_FNS = {"admin_session_present", "ledger_fx_shares_settle", "ledger_fx_shares_settle_pending", "ledger_fx_refund_settle",
                    "ledger_fx_evidence_state", "ledger_fx_account_holds", "ledger_set_fx_shares",
                    "ledger_fx_shares_pending_gated"}
FINAL_SHARES_RULES = {"ledger_settlement_confirmed", "ledger_fx_settlement_usable", "ledger_fx_line_usable",
                      "ledger_fx_rate_state", "ledger_settlement_receipt_verified"}  # which evidence counts (Q-115): owner-only, not definers
FINAL_SHARES_REPLACED = {"ledger_post_donation", "ledger_post_stripe_donation", "ledger_reversal_state",
                         "agency_commission_post", "payout_blocks_in_force", "ledger_payout_figures",
                         "ledger_payout_shadow_build", "ledger_payout_batch_close", "ledger_fx_settle",
                         "ledger_fx_unsettled", "ledger_fx_settle_pending", "ledger_settlement_ready",
                         "ledger_settlement_rematch", "ledger_settlement_receipt_record",
                         "ledger_settlement_sync_apply", "ledger_settlement_preview", "ledger_admin_summary", "ledger_admin_entries"}


def test_the_final_shares_head_adds_two_owner_only_definers_and_repins_only_the_bodies_it_replaces():
    """Head 0122: seven owner-only definers and the poster's gated walker, five owner-only rules that are no definers, three
    append-only tables, 0097's fence on ten more relations and the replaced bodies above; every signature, ACL and role is the preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(FINAL_SHARES_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(FINAL_SHARES_HEAD))
    assert list(FIXTURE_FINAL_SHARES["heads"]) == [FINAL_SHARES_HEAD]
    assert snapshot.digest(snap) == FIXTURE_FINAL_SHARES["heads"][FINAL_SHARES_HEAD]
    assert snap == FIXTURE_FINAL_SHARES["snapshots"][FIXTURE_FINAL_SHARES["heads"][FINAL_SHARES_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, FINAL_SHARES_HEAD) == FIXTURE_FINAL_SHARES["behaviours"][
        FIXTURE_FINAL_SHARES["behaviour_heads"][FINAL_SHARES_HEAD]]
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == (
        FINAL_SHARES_FNS | FINAL_SHARES_RULES | FINAL_SHARES_REPLACED)
    assert set(snap["definers"]) - set(before["definers"]) == FINAL_SHARES_FNS
    tables = ("ledger_fx_share_settlements", "ledger_fx_refund_settlements", "ledger_fx_shares_switch")
    fenced = ("ledger_fx_share_settlements", "ledger_fx_settlements", "ledger_settlement_lines",
              "ledger_settlement_matches", "ledger_settlement_batches", "ledger_settlements", "ledger_settlement_states",
              "ledger_settlement_line_states", "ledger_settlement_discrepancies", "ledger_settlement_receipts")
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"{t}.{t}_{s}" for t in tables for s in ("append_only", "append_only_truncate")} | {
        f"{t}.{t}_payout_fence" for t in fenced}
    assert all(snap["runtime_rights"][t] == [] for t in tables)
    assert {n: snap["fn_acls"][n] for n in FINAL_SHARES_FNS | FINAL_SHARES_RULES if snap["fn_acls"][n]} == {
        "ledger_fx_shares_pending_gated": ["hyperchat_ledger_poster"]}
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in FINAL_SHARES_FNS | FINAL_SHARES_RULES} == before[k], k
    assert snap["roles"] == before["roles"]
    assert found(at(FINAL_SHARES_HEAD), FINAL_SHARES_HEAD) == []


@pytest.mark.parametrize("how", WEAKER_ADMIN_CHECKS)
@pytest.mark.parametrize("name", SESSION_READS)
def test_an_administrator_read_without_its_full_check_is_body_drift(name, how):
    """Both texts come from the migration: its own body is the pinned one, the weakened one is flagged. No database;
    test_verify_db alters the real function."""
    head = SESSION_READS[name]
    statements, _ = _head_inputs(head)
    (sql,) = [s for s in statements if f"FUNCTION public.{name}(" in s and "$$" in s]

    def verdict(text):
        cat = at(head)
        (row,) = [r for r in cat["functions"] if r["name"] == name]
        row["src"] = _statement_objects([text])[0][name]
        return found(cat, head)
    assert verdict(sql) == []
    assert verdict(weaken_admin_check(sql, how)) == ["body_drift"]


@pytest.mark.parametrize("how", WEAKER_SESSION_CHECKS)
def test_a_weaker_session_check_of_the_reads_is_body_drift(how):
    statements, _ = _head_inputs(FINAL_SHARES_HEAD)
    (sql,) = [s for s in statements if "FUNCTION public.admin_session_present(" in s and "$$" in s]
    cat = at(FINAL_SHARES_HEAD)
    (row,) = [r for r in cat["functions"] if r["name"] == "admin_session_present"]
    row["src"] = _statement_objects([sql])[0]["admin_session_present"]
    assert found(cat, FINAL_SHARES_HEAD) == []
    row["src"] = _statement_objects([weaken_session_check(sql, how)])[0]["admin_session_present"]
    assert found(cat, FINAL_SHARES_HEAD) == ["body_drift"]



@pytest.mark.parametrize("answer", ["true", "p_receipt IS NOT NULL"])
def test_a_verified_receipt_rule_that_says_yes_is_body_drift(answer):
    """0122's own text answers no for every receipt and is the pinned one; any other answer is reported."""
    statements, _ = _head_inputs(FINAL_SHARES_HEAD)
    name = receipt_standin.FUNCTION
    (sql,) = [s for s in statements if f"CREATE FUNCTION public.{name}(" in s]
    assert re.sub(r"--.*", "", sql.split("$$")[1]).split() == ["SELECT", "false"]
    cat = at(FINAL_SHARES_HEAD)
    (row,) = [r for r in cat["functions"] if r["name"] == name]
    row["src"] = _statement_objects([sql])[0][name]
    assert found(cat, FINAL_SHARES_HEAD) == []
    assert sql.count("SELECT false") == 1
    row["src"] = _statement_objects([sql.replace("SELECT false", f"SELECT {answer}")])[0][name]
    assert found(cat, FINAL_SHARES_HEAD) == ["body_drift"]


def test_nothing_the_product_ships_knows_the_receipt_stand_in_or_changes_the_rule():
    """The stand-in is a test's. The application names the rule only where it is pinned and protected, and one migration
    writes its text; the migration that brings the real verification edits this test."""
    root = Path(__file__).resolve().parents[3]
    texts = {p.relative_to(root).as_posix(): p.read_text(encoding="utf-8", errors="replace")
             for top in ("backend/app", "database", "deploy") for p in (root / top).rglob("*")
             if p.is_file() and p.suffix != ".pyc"}
    assert len(texts) > 200
    for word in (receipt_standin.MARK, receipt_standin.test_only_receipts_count_as_verified.__name__, "receipt_standin",
                 receipt_standin.standin_sql("true")):
        assert [p for p, t in texts.items() if word in t] == [], word
    named = {p for p, t in texts.items() if receipt_standin.FUNCTION in t}
    assert named == {"backend/app/payments/verify.py", "backend/app/backup/protected_objects.json",
                     "database/migrations/versions/0122_ledger_fx_final_shares.py", "database/tests/test_migrations.py"}

@pytest.mark.parametrize("column, value, problem", [("provolatile", "s", "function_attr:provolatile"),
                                                    ("prosecdef", False, "security")])
def test_the_session_check_of_the_reads_stays_volatile_and_a_definer(column, value, problem):
    cat = at(FINAL_SHARES_HEAD)
    (row,) = [r for r in cat["functions"] if r["name"] == "admin_session_present"]
    row[column] = value
    assert found(cat, FINAL_SHARES_HEAD) == [problem]


HELD_FUNDS_HEAD = "0123"  # Q-25, Q-132: only an approved donation is payable; a rejected one's money is held apart
FIXTURE_HELD_FUNDS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{HELD_FUNDS_HEAD}.json"))
                                .read_text(encoding="utf-8"))
HELD_FUNDS_ACLS = {"ledger_payout_exported": ["hyperchat_readonly"], "ledger_payout_donations": ["hyperchat_readonly"],
                   "ledger_held_sync": [], "ledger_set_held_funds": [],
                   "ledger_held_pending_gated": ["hyperchat_ledger_poster"],
                   "payout_safeguards_missing": [], "agency_payment_safeguards_missing": [], "payout_safeguard_guard": [],
                   "agency_payment_safeguard_guard": []}
HELD_FUNDS_REPLACED = {"ledger_payout_figures", "ledger_payout_shadow_build", "ledger_fx_shares_settle",
                       "ledger_fx_account_holds", "agency_commission_post", "ledger_admin_entries",
                       "ledger_payout_batch_problem"}
# 0106's trigger functions, unchanged, compared from this head on
HELD_FUNDS_ADOPTED = {"agency_invoice_payment_correction_guard", "agency_invoice_payment_reference_claim",
                      "agency_invoice_payment_reference_release"}


def test_the_held_funds_head_adds_its_functions_and_repins_only_the_bodies_it_replaces():
    """Head 0123: two reader functions behind the payout figures, two owner-only definers and the poster's gated walker,
    three append-only tables, the payout fence on three relations, seven replaced bodies, two lists of safeguards with
    their guard on seven tables, and the triggers of three agency payment tables with their functions; nothing else."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(HELD_FUNDS_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(HELD_FUNDS_HEAD))
    assert list(FIXTURE_HELD_FUNDS["heads"]) == [HELD_FUNDS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_HELD_FUNDS["heads"][HELD_FUNDS_HEAD]
    assert snap == FIXTURE_HELD_FUNDS["snapshots"][FIXTURE_HELD_FUNDS["heads"][HELD_FUNDS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, HELD_FUNDS_HEAD) == FIXTURE_HELD_FUNDS["behaviours"][
        FIXTURE_HELD_FUNDS["behaviour_heads"][HELD_FUNDS_HEAD]]
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == (
        set(HELD_FUNDS_ACLS) | HELD_FUNDS_REPLACED | HELD_FUNDS_ADOPTED)
    assert set(snap["definers"]) - set(before["definers"]) == {
        "ledger_held_sync", "ledger_set_held_funds", "ledger_held_pending_gated"} | HELD_FUNDS_ADOPTED
    tables = ("ledger_held_moves", "ledger_payout_instruction_donations", "ledger_held_funds_switch")
    agency = ("agency_finance_switches", "agency_invoice_payments", "agency_invoice_payment_voids")
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"{t}.{t}_{s}" for t in tables + agency for s in ("append_only", "append_only_truncate")} | {
        "agency_invoice_payments.agency_invoice_payments_correction",
        "agency_invoice_payments.agency_invoice_payments_claim",
        "agency_invoice_payment_voids.agency_invoice_payment_voids_release"} | {
        f"{t}.{t}_payout_fence" for t in ("ledger_payout_instruction_donations", "ledger_payout_batch_lines",
                                          "ledger_payout_batch_events")} | {
        f"{t}.{t}_safeguard" for t in (
            "ledger_payout_approval_policy", "ledger_payout_manifests", "ledger_payout_exports",
            "ledger_payout_export_deliveries", "payment_payout_clearances", "agency_finance_switches",
            "agency_invoice_payments")}
    assert all(snap["runtime_rights"][t] == [] for t in tables)
    assert {n: snap["fn_acls"][n] for n in HELD_FUNDS_ACLS} == HELD_FUNDS_ACLS
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in set(HELD_FUNDS_ACLS) | HELD_FUNDS_ADOPTED} == before[k], k
    assert all(snap["fn_acls"][n] == [] for n in HELD_FUNDS_ADOPTED)
    assert snap["roles"] == before["roles"]
    assert found(at(HELD_FUNDS_HEAD), HELD_FUNDS_HEAD) == []


OWNER_RECORDS_HEAD = "0124"  # Q-11: settlement evidence is the recorded owner's
FIXTURE_OWNER_RECORDS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{OWNER_RECORDS_HEAD}.json"))
                                   .read_text(encoding="utf-8"))


def test_the_owner_records_head_opens_only_the_receipt_and_the_closed_transfer_to_the_app_and_guards_every_table():
    """Head 0124: four new app definers (the receipt writer; the closed transfer's preview, record and list), three
    owner-only functions, six append-only tables and an insert guard on eight; every other signature, ACL and role is the
    preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(OWNER_RECORDS_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(OWNER_RECORDS_HEAD))
    fixture = FIXTURE_OWNER_RECORDS
    assert list(fixture["heads"]) == [OWNER_RECORDS_HEAD]
    assert snapshot.digest(snap) == fixture["heads"][OWNER_RECORDS_HEAD]
    assert snap == fixture["snapshots"][fixture["heads"][OWNER_RECORDS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, OWNER_RECORDS_HEAD) == fixture["behaviours"][
        fixture["behaviour_heads"][OWNER_RECORDS_HEAD]]
    new = {"ledger_settlement_owner_grant", "ledger_settlement_owner_guard", "ledger_settlement_transfer_check"}
    app = {"ledger_settlement_receipt_record", "ledger_settlement_transfer_preview", "ledger_settlement_transfer_record",
           "ledger_settlement_transfers_list"}
    tables = {"ledger_settlement_transfers", "ledger_settlement_transfer_payouts", "ledger_settlement_transfer_retentions",
              "ledger_settlement_retention_classes", "ledger_settlement_documents", "ledger_settlement_transfer_deductions"}
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == new | app | {
        "ledger_settlement_import", "ledger_settlement_preview", "ledger_settlement_receipts_list"}
    assert set(snap["definers"]) - set(before["definers"]) == app
    assert all(snap["fn_acls"][n] == ["hyperchat_app"] for n in app) and all(snap["fn_acls"][n] == [] for n in new)
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in new | app} == {
            n: v for n, v in before[k].items() if n not in app}, k
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        *(f"{t}.{t}_{suffix}" for t in tables for suffix in ("append_only", "append_only_truncate")),
        *(f"{t}.{t}_owner_guard" for t in ("ledger_settlement_batches", "ledger_settlement_receipts", *tables))}
    assert all(snap["runtime_rights"][t] == [] for t in tables) and snap["roles"] == before["roles"]
    assert found(at(OWNER_RECORDS_HEAD), OWNER_RECORDS_HEAD) == []


PAYEE_BINDING_HEAD = "0133"  # the payee verification's passkey covers what is recorded
AGENCY_PAYMENT_LIST = "agency_payment_safeguards_missing"
FIXTURE_PAYEE_BINDING = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{PAYEE_BINDING_HEAD}.json"))
                                   .read_text(encoding="utf-8"))


def test_the_payee_binding_head_repins_only_the_list_of_agency_payment_safeguards():
    """Head 0133: one pin moves, the text of 0123's list; every other expectation is the preceding head's exactly; pinned
    by its fixture. The pin is the migration's own text, and its agency function is not a PAY-15 object."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(PAYEE_BINDING_HEAD))
    assert list(FIXTURE_PAYEE_BINDING["heads"]) == [PAYEE_BINDING_HEAD]
    assert snapshot.digest(snap) == FIXTURE_PAYEE_BINDING["heads"][PAYEE_BINDING_HEAD]
    assert snap == FIXTURE_PAYEE_BINDING["snapshots"][FIXTURE_PAYEE_BINDING["heads"][PAYEE_BINDING_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, PAYEE_BINDING_HEAD) == FIXTURE_PAYEE_BINDING["behaviours"][
        FIXTURE_PAYEE_BINDING["behaviour_heads"][PAYEE_BINDING_HEAD]]
    before, name = snapshot.canonical(after_fields(heads[heads.index(PAYEE_BINDING_HEAD) - 1])), AGENCY_PAYMENT_LIST
    assert {k: v for k, v in snap.items() if k != "pins"} == {k: v for k, v in before.items() if k != "pins"}
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == {name}
    assert set(snap["pins"]) == set(before["pins"])
    statements, _ = _head_inputs(PAYEE_BINDING_HEAD)
    (sql,) = [s for s in statements if f"FUNCTION public.{name}(" in s]
    assert snap["pins"][name] == _statement_objects([sql])[0][name]
    assert found(at(PAYEE_BINDING_HEAD), PAYEE_BINDING_HEAD) == []


RECORDS_HEAD = "0135"  # audit records only as the API's own transaction made them
FIXTURE_RECORDS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{RECORDS_HEAD}.json"))
                             .read_text(encoding="utf-8"))


def test_the_audit_record_rights_head_adds_only_the_session_check():
    """Head 0135: administrators' records and accounts, none a PAY-15 payment object. Its expectations are the preceding
    head's and admin_session_hold, which nobody may run; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(RECORDS_HEAD))
    assert list(FIXTURE_RECORDS["heads"]) == [RECORDS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_RECORDS["heads"][RECORDS_HEAD]
    assert snap == FIXTURE_RECORDS["snapshots"][FIXTURE_RECORDS["heads"][RECORDS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, RECORDS_HEAD) == FIXTURE_RECORDS["behaviours"][
        FIXTURE_RECORDS["behaviour_heads"][RECORDS_HEAD]]
    before = snapshot.canonical(after_fields(heads[heads.index(RECORDS_HEAD) - 1]))
    hold = "admin_session_hold"
    assert {k for k in snap if snap[k] != before[k]} == {"functions", "pins", "definers", "fn_acls"}
    assert set(snap["definers"]) - set(before["definers"]) == {hold} and snap["fn_acls"][hold] == []
    for part in ("functions", "pins", "fn_acls"):
        assert {n: v for n, v in snap[part].items() if n != hold} == before[part]
    assert found(at(RECORDS_HEAD), RECORDS_HEAD) == []


@pytest.mark.parametrize("change", [{"src": "0" * 32}, {"prosecdef": False}])
def test_a_weaker_session_check_is_reported(change):
    """Any other text of admin_session_hold, at its own head and at the newest."""
    for head in (RECORDS_HEAD, verify.EXPECTED_HEADS[-1]):
        cat = at(head)
        (row,) = [f for f in cat["functions"] if f["name"] == "admin_session_hold"]
        row.update(change)
        assert found(cat, head) == ["body_drift" if "src" in change else "security"]


DECISIONS_HEAD = "0136"  # a passkey for rejections and administrators' renames
FIXTURE_DECISIONS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{DECISIONS_HEAD}.json"))
                               .read_text(encoding="utf-8"))


def test_the_decision_passkeys_head_moves_no_payment_expectation():
    """Head 0136: applications and creators' names, none a PAY-15 payment object; its expectations are the preceding
    head's exactly; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(DECISIONS_HEAD))
    assert list(FIXTURE_DECISIONS["heads"]) == [DECISIONS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_DECISIONS["heads"][DECISIONS_HEAD]
    assert snap == FIXTURE_DECISIONS["snapshots"][FIXTURE_DECISIONS["heads"][DECISIONS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, DECISIONS_HEAD) == FIXTURE_DECISIONS["behaviours"][
        FIXTURE_DECISIONS["behaviour_heads"][DECISIONS_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(DECISIONS_HEAD) - 1]))
    assert found(at(DECISIONS_HEAD), DECISIONS_HEAD) == []


SESSIONS_HEAD = "0137"  # an administrator's name only while they are signed in
FIXTURE_SESSIONS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{SESSIONS_HEAD}.json"))
                              .read_text(encoding="utf-8"))


def test_the_administrator_sessions_head_re_pins_three_bodies_and_nothing_else():
    """Head 0137: 24 bodies ask for a signed-in administrator, two of them pinned here, and the list of agency payment
    safeguards expects the new text of a third; every other expectation is the preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(SESSIONS_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(SESSIONS_HEAD))
    assert list(FIXTURE_SESSIONS["heads"]) == [SESSIONS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_SESSIONS["heads"][SESSIONS_HEAD]
    assert snap == FIXTURE_SESSIONS["snapshots"][FIXTURE_SESSIONS["heads"][SESSIONS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, SESSIONS_HEAD) == FIXTURE_SESSIONS["behaviours"][
        FIXTURE_SESSIONS["behaviour_heads"][SESSIONS_HEAD]]
    assert {k for k in snap if snap[k] != before[k]} == {"pins"} and set(snap["pins"]) == set(before["pins"])
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"][n]} == {
        "ledger_creator_rate_set", "ledger_admin_creator_rates", AGENCY_PAYMENT_LIST}
    assert found(at(SESSIONS_HEAD), SESSIONS_HEAD) == []


AGENCY_PAYMENTS_HEAD = "0138"  # an agency invoice that had a payment keeps its amount
FIXTURE_AGENCY_PAYMENTS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{AGENCY_PAYMENTS_HEAD}.json"))
                                     .read_text(encoding="utf-8"))


def test_the_agency_payment_safeguards_head_repins_only_the_list_of_agency_payment_safeguards():
    """Head 0138: agency invoices and their hand-made records, none a PAY-15 payment object. One pin moves, the
    migration's own text of 0123's list; every other expectation is the preceding head's; pinned by its fixture."""
    head, fixture = AGENCY_PAYMENTS_HEAD, FIXTURE_AGENCY_PAYMENTS
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(head))
    assert list(fixture["heads"]) == [head]
    assert snapshot.digest(snap) == fixture["heads"][head] and snap == fixture["snapshots"][fixture["heads"][head]]
    assert snapshot.behaviour(i10_problems, snap, head) == fixture["behaviours"][fixture["behaviour_heads"][head]]
    before, name = snapshot.canonical(after_fields(heads[heads.index(head) - 1])), AGENCY_PAYMENT_LIST
    statements, _ = _head_inputs(head)
    (sql,) = [s for s in statements if f"FUNCTION public.{name}(" in s]
    assert before["pins"][name] != _statement_objects([sql])[0][name]
    assert snap == {**before, "pins": {**before["pins"], name: _statement_objects([sql])[0][name]}}
    assert found(at(head), head) == []


REGISTRATION_HEAD, AUTHORIZATION_HEAD = "0139", "0140"  # six functions pinned as they are; then their corrections
FIXTURE_AUTHORIZATION = {h: json.loads((Path(__file__).with_name(f"verify_head_snapshot_{h}.json")).read_text(
    encoding="utf-8")) for h in (REGISTRATION_HEAD, AUTHORIZATION_HEAD)}
AUTHORIZATION = {"stepup_consume", "stepup_session_aal", "stepup_guard_challenges", "stepup_approve_credential",
                 "admin_account_record", "auth_guard_sessions"}


def test_the_registration_head_adopts_six_functions_and_the_next_one_changes_only_their_pins():
    heads, snaps = list(verify.HEAD_DELTAS), {}
    for head in (REGISTRATION_HEAD, AUTHORIZATION_HEAD):
        fixture, snap = FIXTURE_AUTHORIZATION[head], snapshot.canonical(after_fields(head))
        assert list(fixture["heads"]) == [head]
        assert snapshot.digest(snap) == fixture["heads"][head]
        assert snap == fixture["snapshots"][fixture["heads"][head]]
        assert snapshot.behaviour(i10_problems, snap, head) == fixture["behaviours"][fixture["behaviour_heads"][head]]
        assert found(at(head), head) == []
        snaps[head] = snap
    before = snapshot.canonical(after_fields(heads[heads.index(REGISTRATION_HEAD) - 1]))
    registered, corrected = snaps[REGISTRATION_HEAD], snaps[AUTHORIZATION_HEAD]
    for part in ("functions", "pins", "fn_acls"):
        assert set(registered[part]) - set(before[part]) == AUTHORIZATION
        assert {n: v for n, v in registered[part].items() if n not in AUTHORIZATION} == before[part]
    assert {k for k in corrected if corrected[k] != registered[k]} == {"pins"}
    assert {n for n in corrected["pins"] if corrected["pins"][n] != registered["pins"].get(n)} == AUTHORIZATION


@pytest.mark.parametrize("name", sorted(AUTHORIZATION))
@pytest.mark.parametrize("change", ["src", "prosecdef"])
def test_a_weaker_authorization_function_is_reported(name, change):
    """Any other text or security mode of the six: when they are registered, when they are corrected and at the newest
    head. Neither head takes the other's text."""
    for head in (REGISTRATION_HEAD, AUTHORIZATION_HEAD, verify.EXPECTED_HEADS[-1]):
        cat = at(head)
        (row,) = [f for f in cat["functions"] if f["name"] == name]
        other = head_expectations(AUTHORIZATION_HEAD if head == REGISTRATION_HEAD else REGISTRATION_HEAD).pins[name]
        row[change] = other if change == "src" else not row["prosecdef"]
        assert found(cat, head) == ["body_drift" if change == "src" else "security"]


APPROVAL_SESSION_HEAD = "0134"
FIXTURE_APPROVAL_SESSION = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{APPROVAL_SESSION_HEAD}.json"))
                                      .read_text(encoding="utf-8"))


def test_the_approval_session_head_is_its_generated_snapshot():
    """Head 0134: what the verifier expects there is exactly the committed snapshot, and it accepts that catalog."""
    snap = snapshot.canonical(after_fields(APPROVAL_SESSION_HEAD))
    assert list(FIXTURE_APPROVAL_SESSION["heads"]) == [APPROVAL_SESSION_HEAD]
    assert snapshot.digest(snap) == FIXTURE_APPROVAL_SESSION["heads"][APPROVAL_SESSION_HEAD]
    assert snap == FIXTURE_APPROVAL_SESSION["snapshots"][FIXTURE_APPROVAL_SESSION["heads"][APPROVAL_SESSION_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, APPROVAL_SESSION_HEAD) == FIXTURE_APPROVAL_SESSION["behaviours"][
        FIXTURE_APPROVAL_SESSION["behaviour_heads"][APPROVAL_SESSION_HEAD]]
    assert found(at(APPROVAL_SESSION_HEAD), APPROVAL_SESSION_HEAD) == []


RESERVES_HEAD = "0150"  # creator reserves, owner-approved adjustments, one confirmation after a restore
FIXTURE_RESERVES = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{RESERVES_HEAD}.json"))
                              .read_text(encoding="utf-8"))


def _both_directions(head):
    (path,) = VERSIONS_DIR.glob(f"{head}_*.py")
    for way in ("upgrade", "downgrade"):
        with migration_files():
            spec = importlib.util.spec_from_file_location("_both" + head, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.op = op = _RecordingOp()
            getattr(module, way)()
        yield module, op.statements


def test_0150_locks_every_table_it_changes_before_it_asks_and_checks_create_last():
    """Both directions: one lock order, each table in the strongest mode at once, then the question. A table that is only
    referenced or indexed by the upgrade is locked by that statement, in its strongest mode too."""
    orders = []
    for module, statements in _both_directions(RESERVES_HEAD):
        locks = [s for s in statements if s.startswith("LOCK TABLE")]
        assert statements[:len(locks)] == locks and "RAISE EXCEPTION" in statements[len(locks)]
        assert statements[-1] == module.CREATE_GONE_SQL and "hyperchat_history" in statements[-1]
        mode = {t: re.search(r"IN (.+) MODE$", s).group(1) for s in locks for t in re.findall(r"public\.\w+", s)}
        order, upgrade = list(mode), len(locks) == 2
        sql = ";\n".join(s for s in statements if "$$" not in s)
        full = set(re.findall(r"(?:ALTER TABLE|DROP TRIGGER \w+ ON) (public\.\w+)", sql))
        full |= {t for s in re.findall(r"DROP TABLE ([^;]+)", sql) for t in re.findall(r"public\.\w+", s)}
        triggered = set(re.findall(r"CREATE TRIGGER \w+ [A-Z ]+ ON (public\.\w+)", sql))
        new = set(module.NEW_TABLES) if upgrade else set()
        assert full - new <= {t for t in mode if mode[t] == "ACCESS EXCLUSIVE"}
        assert triggered - new <= {t for t in mode if mode[t] in ("SHARE ROW EXCLUSIVE", "EXCLUSIVE", "ACCESS EXCLUSIVE")}
        asked = set(re.findall(r"(?:FROM|JOIN) (public\.\w+)", statements[len(locks)]))
        assert asked and asked <= set(mode)
        orders.append(order)
    assert orders[1][:len(orders[0])] == orders[0]


def test_0150_creates_the_history_function_again_as_its_owner_with_0114s_rights():
    """Both directions: never replaced (PostgreSQL asks for EXECUTE then, which its owner does not hold), dropped without
    CASCADE, and 0114's REVOKE and GRANT again before the role is left. No other right is lent than CREATE."""
    (path,) = VERSIONS_DIR.glob("0114_*.py")
    spec = importlib.util.spec_from_file_location("_history0114", path)
    first = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(first)
    first.op = _RecordingOp()
    first._create_closed()
    lent = first.op.statements.index("GRANT CREATE ON SCHEMA public TO hyperchat_history")
    grant, role, _, *rest = first.op.statements[lent:]
    for (module, statements), body in zip(_both_directions(RESERVES_HEAD), (None, first.CLOSED_SQL), strict=True):
        at = statements.index(grant)
        assert statements[at:at + 4 + len(rest)] == [
            grant, role, f"DROP FUNCTION {first.CLOSED}", body or module.HISTORY_SQL, *rest]
        assert statements.count(grant) == statements.count(role) == 1
        assert not [s for s in statements if "CREATE OR REPLACE FUNCTION public.admin_closed_history" in s]


def test_the_reserves_head_opens_only_the_owner_records_to_the_app_and_holds_every_payout_table():
    """Head 0150: ten app definers, three reader functions, eighteen owner-only ones, five append-only tables, thirteen replaced
    bodies and one trigger on each of the ten tables that wait for the confirmation; every other signature, ACL and role is
    0124's, except the history reader's columns of the three owner records."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(RESERVES_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(RESERVES_HEAD))
    fixture = FIXTURE_RESERVES
    assert list(fixture["heads"]) == [RESERVES_HEAD]
    assert snapshot.digest(snap) == fixture["heads"][RESERVES_HEAD]
    assert snap == fixture["snapshots"][fixture["heads"][RESERVES_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, RESERVES_HEAD) == fixture["behaviours"][
        fixture["behaviour_heads"][RESERVES_HEAD]]
    app = {"ledger_shadow_adjustment_record", "ledger_creator_reserve_record", "ledger_payout_restore_confirm",
           "ledger_creator_reserves_list", "ledger_creator_adjustments_list", "ledger_payout_restore_state",
           "ledger_creator_reserve_own", "ledger_creator_reinstatements_list", "ledger_creator_reserve_preview",
           "ledger_payout_batch_stopped"}
    read = {"ledger_donation_arrived", "ledger_creator_reserve_steps", "ledger_payout_shares"}
    closed = {"ledger_owner_records_state", "ledger_payout_restore_confirmed", "ledger_payout_restore_guard",
              "ledger_creator_exported_batches", "ledger_creator_facts", "ledger_standing_rejections",
              "ledger_not_counting", "ledger_creator_debts", "ledger_reinstatements_due", "ledger_reinstatements_missing",
              "ledger_reinstatement_unmarked", "ledger_reinstatement_record", "ledger_debt_problem", "ledger_payout_open",
              "ledger_payout_stop", "ledger_creator_money", "ledger_write_offs_open", "payout_blocks_of"}
    owner = {"ledger_creator_reserve_events", "ledger_payout_restore_confirmations"}
    calculated = {"ledger_payout_instruction_shares", "ledger_reinstatement_marks", "ledger_reinstatement_notes"}
    tables = owner | calculated
    held = {"ledger_payout_batches", "ledger_payout_instruction_voids", "ledger_payout_batch_events",
            "ledger_payout_manifests", "ledger_payout_exports", "ledger_payout_export_deliveries",
            "payment_payout_clearances", *calculated}
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == app | read | closed | {
        "ledger_payout_walk_prepare", "ledger_payout_shadow_build", "ledger_payout_exported",
        "ledger_payout_batch_payment_block", "ledger_payout_batch_reject",
        "ledger_adjustments_guard", "ledger_payout_figures", "ledger_payout_batch_problem", "ledger_payout_batch_close",
        "payout_blocks_in_force", "admin_closed_history",
        "payment_payout_block_rows", "payment_evidence_fp"}
    assert set(snap["definers"]) - set(before["definers"]) == app | {"payout_blocks_of"}
    assert set(before["definers"]) <= set(snap["definers"])
    for names, roles in ((app, ["hyperchat_app"]), (read, ["hyperchat_readonly"]), (closed, [])):
        assert all(snap["fn_acls"][n] == roles for n in names), names
    for k in ("functions", "fn_acls"):
        assert {n: v for n, v in snap[k].items() if n not in app | read | closed} == {
            n: v for n, v in before[k].items() if n not in app}, k
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        *(f"{t}.{t}_{suffix}" for t in tables for suffix in ("append_only", "append_only_truncate")),
        *(f"{t}.{t}_owner_guard" for t in owner),
        *(f"{t}.{t}_payout_fence" for t in ("ledger_creator_reserve_events", "ledger_payout_instruction_shares",
                                            "payment_recovery_events")),
        *(f"{t}.{t}_unconfirmed" for t in held)}
    assert set(before["triggers"]) <= set(snap["triggers"])
    assert all(snap["runtime_rights"][t] == [] for t in tables) and snap["roles"] == before["roles"]
    assert found(at(RESERVES_HEAD), RESERVES_HEAD) == []


RESERVED_HEAD = "0152"  # a number without a change (Q-138)
FIXTURE_RESERVED = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{RESERVED_HEAD}.json"))
                              .read_text(encoding="utf-8"))


def test_the_reserved_number_moves_no_payment_expectation():
    """Its expectations are the preceding head's exactly; pinned by its fixture."""
    heads = list(verify.HEAD_DELTAS)
    snap = snapshot.canonical(after_fields(RESERVED_HEAD))
    assert list(FIXTURE_RESERVED["heads"]) == [RESERVED_HEAD]
    assert snapshot.digest(snap) == FIXTURE_RESERVED["heads"][RESERVED_HEAD]
    assert snap == FIXTURE_RESERVED["snapshots"][FIXTURE_RESERVED["heads"][RESERVED_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, RESERVED_HEAD) == FIXTURE_RESERVED["behaviours"][
        FIXTURE_RESERVED["behaviour_heads"][RESERVED_HEAD]]
    assert snap == snapshot.canonical(after_fields(heads[heads.index(RESERVED_HEAD) - 1]))
    assert found(at(RESERVED_HEAD), RESERVED_HEAD) == []


def test_the_reserved_number_has_no_statement_to_run():
    """Read as text: four version names and two functions that only pass, so nothing can be added to it unseen."""
    (path,) = (Path(__file__).parents[3] / "database" / "migrations" / "versions").glob(f"{RESERVED_HEAD}_*.py")
    doc, *body = ast.parse(path.read_text(encoding="utf-8")).body
    assert isinstance(doc, ast.Expr) and isinstance(doc.value, ast.Constant)
    names, functions = body[:4], body[4:]
    assert {n.targets[0].id: n.value.value for n in names} == {
        "revision": RESERVED_HEAD, "down_revision": list(verify.HEAD_DELTAS)[list(verify.HEAD_DELTAS).index(RESERVED_HEAD) - 1],
        "branch_labels": None, "depends_on": None}
    assert [f.name for f in functions] == ["upgrade", "downgrade"]
    assert all([type(s) for s in f.body] == [ast.Pass] and not f.decorator_list for f in functions)


G6_HEAD = "0153"  # Q92-G6: the Stripe reconciler compares the listed state
FIXTURE_G6 = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{G6_HEAD}.json")).read_text(encoding="utf-8"))
G6_FNS = {"payment_reconciler_record": "6d7921dc4c107b50e9d1a061dbf29f15",
          "payment_payout_block_rows": "ff017d3b0d1115c88594e8ae660f1b67"}


def test_the_reconciler_state_head_repins_two_definers_and_adds_one_readonly_table_and_changes_nothing_else():
    """Head 0153: the two 0088 bodies re-pinned (signatures, definers and EXECUTE unchanged), one table with
    hyperchat_readonly SELECT and no runtime right; every other expectation is the preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(G6_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(G6_HEAD))
    assert list(FIXTURE_G6["heads"]) == [G6_HEAD]
    assert snapshot.digest(snap) == FIXTURE_G6["heads"][G6_HEAD]
    assert snap == FIXTURE_G6["snapshots"][FIXTURE_G6["heads"][G6_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, G6_HEAD) == FIXTURE_G6["behaviours"][
        FIXTURE_G6["behaviour_heads"][G6_HEAD]]
    assert {n: snap["pins"][n] for n in G6_FNS} == G6_FNS
    assert {n: v for n, v in snap["pins"].items() if n not in G6_FNS} == {n: v for n, v in before["pins"].items()
                                                                          if n not in G6_FNS}
    for k in ("functions", "fn_acls", "definers", "roles"):
        assert snap[k] == before[k], k
    fence = "stripe_reconciler_last_seen.stripe_reconciler_last_seen_payout_fence"  # 0097 L2: the block reads it
    assert {t: v for t, v in snap["triggers"].items() if t != fence} == before["triggers"]
    assert snap["triggers"][fence] == ["payout_source_fence", "AFTER", "STATEMENT", ["DELETE", "INSERT", "TRUNCATE",
                                                                                      "UPDATE"]]
    assert snap["runtime_rights"]["stripe_reconciler_last_seen"] == []
    assert found(at(G6_HEAD), G6_HEAD) == []


G4_HEAD = "0157"  # Q92-G4: Razorpay's refunds and disputes
FIXTURE_G4 = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{G4_HEAD}.json")).read_text(encoding="utf-8"))
G4_REPLACED = {"payment_reconciler_record", "payment_payout_block_rows", "payment_payout_gate", "payment_reversal_monitor",
               "payment_stripe_coverage", "payment_evidence_fp"}  # monitor, coverage: Q92-G5; fp: the records' references
G4_NEW = {"payment_razorpay_coverage", "payment_razorpay_reconciler_record", "payment_owner_reversal_record"}


def test_the_lost_reversal_head_adds_its_three_definers_and_three_tables_and_changes_nothing_else():
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(G4_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(G4_HEAD))
    assert snapshot.digest(snap) == FIXTURE_G4["heads"][G4_HEAD]
    assert snap == FIXTURE_G4["snapshots"][FIXTURE_G4["heads"][G4_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, G4_HEAD) == FIXTURE_G4["behaviours"][
        FIXTURE_G4["behaviour_heads"][G4_HEAD]]
    assert {n for n in snap["pins"] if snap["pins"][n] != before["pins"].get(n)} == G4_REPLACED | G4_NEW
    assert set(snap["functions"]) - set(before["functions"]) == G4_NEW
    assert {n: snap["functions"][n] for n in before["functions"]} == before["functions"]
    assert {n: snap["fn_acls"][n] for n in before["fn_acls"]} == before["fn_acls"]  # the replaced ones keep theirs
    assert snap["fn_acls"]["payment_razorpay_reconciler_record"] == ["hyperchat_paymonitor"]
    assert snap["fn_acls"]["payment_razorpay_coverage"] == ["hyperchat_paymonitor", "hyperchat_readonly"]
    assert snap["roles"] == before["roles"] and snap["runtime_rights"]["razorpay_reconciler_runs"] == []
    assert snap["fn_acls"]["payment_owner_reversal_record"] == ["hyperchat_app"]
    records, marks = "payment_owner_reversal_records", "payment_full_check_marks"
    assert snap["runtime_rights"][records] == [] == snap["runtime_rights"][marks]
    # 0097 L2: the payout block or gate reads all three; the owner's two are append-only
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"{t}.{t}_payout_fence" for t in ("razorpay_reconciler_runs", records, marks)} | {
        f"{t}.{t}_{guard}" for t in (records, marks) for guard in ("guard", "guard_truncate")}
    assert found(at(G4_HEAD), G4_HEAD) == []


FEE_READ_HEAD = "0154"  # creator fee read
FIXTURE_FEE_READ = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{FEE_READ_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_fee_read_head_adds_one_reader_and_changes_nothing_else():
    """Head 0154: ledger_admin_creator_fee joins as a hyperchat_app-only definer; every other expectation, 0102's two
    functions included, is the preceding head's."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(FEE_READ_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(FEE_READ_HEAD))
    assert list(FIXTURE_FEE_READ["heads"]) == [FEE_READ_HEAD]
    assert snapshot.digest(snap) == FIXTURE_FEE_READ["heads"][FEE_READ_HEAD]
    assert snap == FIXTURE_FEE_READ["snapshots"][FIXTURE_FEE_READ["heads"][FEE_READ_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, FEE_READ_HEAD) == FIXTURE_FEE_READ["behaviours"][
        FIXTURE_FEE_READ["behaviour_heads"][FEE_READ_HEAD]]
    reader = "ledger_admin_creator_fee"
    for k in ("functions", "pins", "fn_acls"):
        assert set(snap[k]) - set(before[k]) == {reader}, k
        assert {n for n in before[k] if snap[k][n] != before[k][n]} == set(), k
    assert snap["fn_acls"][reader] == ["hyperchat_app"]
    assert set(snap["definers"]) - set(before["definers"]) == {reader}
    assert all(snap[k] == before[k] for k in ("triggers", "runtime_rights", "roles"))
    assert found(at(FEE_READ_HEAD), FEE_READ_HEAD) == []


EVIDENCE_HEAD = "0155"  # settlement fee and tax evidence, settlement lines read, discrepancy currencies
FIXTURE_EVIDENCE = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{EVIDENCE_HEAD}.json")).read_text(
    encoding="utf-8"))


def test_the_evidence_head_re_pins_four_settlement_functions_and_adds_one_reader():
    """Head 0155: row_ok, import, sync_apply and discrepancies_list get new bodies (same signatures, definers and ACLs)
    and ledger_admin_settlement_lines joins as a hyperchat_app-only definer; nothing else changes."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(EVIDENCE_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(EVIDENCE_HEAD))
    assert list(FIXTURE_EVIDENCE["heads"]) == [EVIDENCE_HEAD]
    assert snapshot.digest(snap) == FIXTURE_EVIDENCE["heads"][EVIDENCE_HEAD]
    assert snap == FIXTURE_EVIDENCE["snapshots"][FIXTURE_EVIDENCE["heads"][EVIDENCE_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, EVIDENCE_HEAD) == FIXTURE_EVIDENCE["behaviours"][
        FIXTURE_EVIDENCE["behaviour_heads"][EVIDENCE_HEAD]]
    reader = "ledger_admin_settlement_lines"
    changed = {"ledger_settlement_row_ok", "ledger_settlement_import", "ledger_settlement_sync_apply",
               "ledger_settlement_discrepancies_list"}
    for k in ("functions", "pins", "fn_acls"):
        assert set(snap[k]) - set(before[k]) == {reader}, k
        assert {n for n in before[k] if snap[k][n] != before[k][n]} == (changed if k == "pins" else set()), k
    assert snap["fn_acls"][reader] == ["hyperchat_app"]
    assert set(snap["definers"]) - set(before["definers"]) == {reader}
    assert all(snap[k] == before[k] for k in ("triggers", "runtime_rights", "roles"))
    assert found(at(EVIDENCE_HEAD), EVIDENCE_HEAD) == []


CONTROLS_HEAD = "0156"  # settlement sync controls
FIXTURE_CONTROLS = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{CONTROLS_HEAD}.json")).read_text(
    encoding="utf-8"))
CONTROLS_TABLES = ("ledger_settlement_sync_switches", "ledger_settlement_sync_config_reports")


def test_the_sync_controls_head_adds_the_switch_and_re_pins_the_sync_definers_only():
    """Head 0156: two append-only tables (readonly SELECT, no runtime right), the owner's switch writer (EXECUTE
    hyperchat_app) and the unit's configuration report (EXECUTE hyperchat_settle), both definers; start, apply, report,
    request, stale check and overview get new bodies with their ACLs unchanged, except that the stale check's EXECUTE
    moves from hyperchat_worker to hyperchat_app, the worker process's login. The administrators' history
    function gets a new body and its role four more columns; nothing else changes."""
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(CONTROLS_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(CONTROLS_HEAD))
    assert list(FIXTURE_CONTROLS["heads"]) == [CONTROLS_HEAD]
    assert snapshot.digest(snap) == FIXTURE_CONTROLS["heads"][CONTROLS_HEAD]
    assert snap == FIXTURE_CONTROLS["snapshots"][FIXTURE_CONTROLS["heads"][CONTROLS_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, CONTROLS_HEAD) == FIXTURE_CONTROLS["behaviours"][
        FIXTURE_CONTROLS["behaviour_heads"][CONTROLS_HEAD]]
    new = {"ledger_settlement_sync_switch_set", "ledger_settlement_sync_config_report"}
    changed = {"ledger_settlement_sync_start", "ledger_settlement_sync_apply", "ledger_settlement_sync_report",
               "ledger_settlement_sync_request", "ledger_settlement_sync_check_stale", "ledger_settlement_sync_overview",
               HISTORY_FN}
    for k in ("functions", "pins", "fn_acls"):
        assert set(snap[k]) - set(before[k]) == new, k
        assert {n for n in before[k] if snap[k][n] != before[k][n]} == {
            "functions": set(), "pins": changed, "fn_acls": {"ledger_settlement_sync_check_stale"}}[k], k
    assert before["fn_acls"]["ledger_settlement_sync_check_stale"] == ["hyperchat_settle", "hyperchat_worker"]
    assert snap["fn_acls"]["ledger_settlement_sync_check_stale"] == ["hyperchat_app", "hyperchat_settle"]
    assert (snap["fn_acls"]["ledger_settlement_sync_switch_set"],
            snap["fn_acls"]["ledger_settlement_sync_config_report"]) == (["hyperchat_app"], ["hyperchat_settle"])
    assert set(snap["definers"]) - set(before["definers"]) == new
    triggers = {f"{t}.{t}_append_only{s}" for t in CONTROLS_TABLES for s in ("", "_truncate")}
    assert set(snap["triggers"]) - set(before["triggers"]) == triggers
    assert {n: v for n, v in snap["triggers"].items() if n not in triggers} == before["triggers"]
    assert all(snap["runtime_rights"][t] == [] for t in CONTROLS_TABLES)
    columns = {("ledger_settlement_sync_switches", c, HISTORY, "SELECT") for c in ("provider", "enabled", "changed_by",
                                                                                   "changed_at")}
    assert {tuple(e) for e in snap["column_acl"]} - {tuple(e) for e in before["column_acl"]} == columns
    held = [head_expectations(h).holdings[HISTORY] for h in (heads[heads.index(CONTROLS_HEAD) - 1], CONTROLS_HEAD)]
    assert held[0] < held[1] and held[1] - held[0] == {("column", f"public.{t}", c, p) for t, c, _, p in columns}
    for k in ("roles", "owners", "memberships", "schema_usage"):
        assert snap[k] == before[k], k
    assert found(at(CONTROLS_HEAD), CONTROLS_HEAD) == []


def test_the_sync_controls_keep_every_earlier_source_of_the_history_and_put_its_text_back(monkeypatch, tmp_path):
    """The text the migration builds on, and its downgrade runs, is the pinned one of the newest earlier head that has the
    function; every source of it is in the new text, and the columns are the registered ones."""
    path = next(VERSIONS_DIR.glob(f"{CONTROLS_HEAD}_*.py"))
    spec = importlib.util.spec_from_file_location("_m0156_units", path)
    module = importlib.util.module_from_spec(spec)
    with migration_files():
        spec.loader.exec_module(module)
        monkeypatch.setattr(module, "_HERE", tmp_path)  # the first change of a name loads the file once more
    old = hashlib.md5(module.OLD_CLOSED_SQL.split("$$")[1].encode()).hexdigest()
    before = [d["pins"][HISTORY_FN] for h, d in verify.HEAD_DELTAS.items() if h < CONTROLS_HEAD and HISTORY_FN in d["pins"]]
    assert old == before[-1] and set(module.OLD_SOURCES) < set(module.CLOSED_SOURCES)
    assert module.CLOSED_SQL.split("$$")[1].count(" UNION ALL ") == len(module.CLOSED_SOURCES) - 1
    assert all(f"FROM public.{s[0]} t" in module.CLOSED_SQL for s in module.CLOSED_SOURCES)
    assert {t: tuple(c) for t, c in module.CLOSED_COLUMNS.items()} == verify.HISTORY_COLUMNS_0156
    text = path.read_text(encoding="utf-8")
    assert text[text.index("def downgrade"):].count("_recreate_closed(OLD_CLOSED_SQL)") == 1
    # a migration before it that adds a source is followed by itself; one after it is not; two are refused
    later = "HISTORY_SQL = 'its text'\nHISTORY_SOURCES = (('its_table',),)\nHISTORY_COLUMNS = {'its_table': ['at']}\n"
    (tmp_path / "0157_after.py").write_text(later, encoding="utf-8")
    assert module._history_before()[0] == module._HISTORY.CLOSED_SQL
    (tmp_path / "0150_before.py").write_text(later, encoding="utf-8")
    assert module._history_before() == ("its text", (*module._HISTORY.CLOSED_SOURCES, ("its_table",)),
                                        {**module._HISTORY.CLOSED_COLUMNS, "its_table": ["at"]})
    (tmp_path / "0126_before.py").write_text(later, encoding="utf-8")
    with pytest.raises(ValueError):
        module._history_before()


SECOND_PERSON_HEAD = "9159"  # two people say what a "closed" dispute meant
FIXTURE_SECOND = json.loads((Path(__file__).with_name(f"verify_head_snapshot_{SECOND_PERSON_HEAD}.json")).read_text(
    encoding="utf-8"))
SECOND_REPLACED = {"payment_payout_block_rows", "payment_reversal_monitor", "payment_razorpay_reconciler_record",
                   "payment_owner_reversal_record"}


def test_the_second_person_head_adds_its_functions_tables_and_views_and_changes_four_functions_only():
    heads = list(verify.HEAD_DELTAS)
    before = snapshot.canonical(after_fields(heads[heads.index(SECOND_PERSON_HEAD) - 1]))
    snap = snapshot.canonical(after_fields(SECOND_PERSON_HEAD))
    assert snapshot.digest(snap) == FIXTURE_SECOND["heads"][SECOND_PERSON_HEAD]
    assert snap == FIXTURE_SECOND["snapshots"][FIXTURE_SECOND["heads"][SECOND_PERSON_HEAD]]
    assert snapshot.behaviour(i10_problems, snap, SECOND_PERSON_HEAD) == FIXTURE_SECOND["behaviours"][
        FIXTURE_SECOND["behaviour_heads"][SECOND_PERSON_HEAD]]
    new = set(snap["functions"]) - set(before["functions"])
    assert len(new) == 13 and set(snap["definers"]) - set(before["definers"]) == new
    app, both = ["hyperchat_app"], ["hyperchat_app", "hyperchat_readonly"]
    assert {n: r for n in new if (r := snap["fn_acls"][n])} == {
        "provider_case_report": app, "provider_case_answer": app, "provider_case_read": app, "recovery_is_outside": both,
        "recovery_outside_at": both, "provider_cases_unread": ["hyperchat_paymonitor"]}
    assert {n for n in before["pins"] if snap["pins"][n] != before["pins"][n]} == SECOND_REPLACED
    rows = "payment_payout_block_rows"  # its one change of header: jit off
    held = {**before["functions"], rows: {**before["functions"][rows], "proconfig": [
        "search_path=pg_catalog, pg_temp", "jit=off"]}}
    assert {n: snap["functions"][n] for n in held} == held
    for k in ("fn_acls", "triggers"):
        assert {n: snap[k][n] for n in before[k]} == before[k], k
    fenced = ("provider_case_reports", "provider_case_answers", "provider_case_ends")
    tables = ("administrator_persons", *fenced)
    assert all(snap["runtime_rights"][t] == [] for t in tables)
    assert set(snap["triggers"]) - set(before["triggers"]) == {
        f"{t}.{t}_{s}" for t in tables for s in ("guard", "guard_truncate")} | {
        f"{t}.{t}_payout_fence" for t in fenced} | {f"{t}.{t}_record" for t in tables[:3]}
    for k in ("roles", "owners", "memberships"):
        assert snap[k] == before[k], k
    # single columns, never a reason, a reference, a hash, a passkey's grant or, outside the audit log, an administrator
    added = {tuple(row) for row in snap["column_acl"]} - {tuple(row) for row in before["column_acl"]}
    assert len(added) == 28 and {t for t, *_ in added} == set(fenced) and {p for *_, p in added} == {"SELECT"}
    assert {(t, g) for t, c, g, _ in added if c == "actor_user_id"} == {(t, "hyperchat_app") for t in fenced[:2]}
    assert found(at(SECOND_PERSON_HEAD), SECOND_PERSON_HEAD) == []


def test_the_second_person_pins_and_the_four_texts_put_back_are_those_of_the_migration():
    """Computed from the text, so a changed body without its pin fails here, before any database."""
    from tests.payments.test_second_person_units import M

    def md5(sql):
        return [hashlib.md5(body.encode()).hexdigest() for body in sql.split("$$")[1::2]]
    pins = verify.HEAD_DELTAS[SECOND_PERSON_HEAD]["pins"]
    texts = [getattr(M, n) for n in ("OUTSIDE_SQL", "PROBLEM_SQL", "AVAILABLE_SQL", "FINGERPRINT_SQL", "GUARDS_SQL",
                                     "REPORT_SQL", "ANSWER_SQL", "READ_SQL", "PERSON_SET_SQL", "UNREAD_SQL",
                                     "BLOCK_ROWS_NEW", "MONITOR_NEW", "RZ_RECORD_NEW", "OWNER_RECORD_NEW")]
    assert sorted(h for sql in texts for h in md5(sql)) == sorted(pins.values())
    assert set(M.PINS_BEFORE) == SECOND_REPLACED
    for name, sql in (("payment_payout_block_rows", M._M157.BLOCK_ROWS_NEW), ("payment_reversal_monitor", M._M157.MONITOR_NEW),
                      ("payment_razorpay_reconciler_record", M._M157.RZ_RECORD_SQL),
                      ("payment_owner_reversal_record", M._M157.OWNER_RECORD_SQL)):
        earlier = [d["pins"][name] for h, d in verify.HEAD_DELTAS.items() if h < SECOND_PERSON_HEAD and name in d["pins"]][-1]
        assert md5(sql) == [earlier] == [M.PINS_BEFORE[name]], name


def test_the_view_the_verifier_reads_the_proof_through_is_pinned_to_its_text():
    """A database owner could redefine it to say "outside" without the proof, and no other check would tell."""
    cat = at(SECOND_PERSON_HEAD)
    cat["rules"].append({**_rule("provider_case_proofs", "_RETURN", "1", "v"),
                         "definition": " SELECT id AS answer_id,\n    true AS outside,\n    now() AS outside_at\n"
                                       "   FROM public.provider_case_answers a;"})
    assert found(cat, SECOND_PERSON_HEAD) == ["view_definition:provider_case_proofs"]


def test_the_pinned_view_text_is_accepted_whatever_its_line_breaks():
    cat = at(SECOND_PERSON_HEAD)
    text = verify.VIEW_DEFINITIONS["provider_case_proofs"].replace(" FROM", "\n   FROM").replace(", ", ",\n    ")
    cat["rules"].append({**_rule("provider_case_proofs", "_RETURN", "1", "v"), "definition": " " + text})
    assert found(cat, SECOND_PERSON_HEAD) == []
