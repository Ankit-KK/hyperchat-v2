"""Phase 2B (PostgreSQL 17): the I10 negatives on the REAL pristine catalogs the reference venue captured, and the gate
that keeps Phase 2B open until a second independent venue reproduces them (owner 2026-12-14: "keep the verifier's
baseline_unverified status until both independent reference captures agree").

The fixtures are venue A's own captures (database/phase2b/evidence/captures, from the phase2b-pg17 CI job); their
sha256 must equal the committed venue-A manifest, so they cannot drift from the evidence. Each of the eight I10
components (A1-A4, B1-B4) gets a perturbation that must report its specific problem, fail-first, and the untouched
catalog must report none."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from app.payments import verify

ROOT = Path(__file__).resolve().parents[3]
EVIDENCE = ROOT / "database" / "phase2b" / "evidence"
_spec = importlib.util.spec_from_file_location("phase2b_manifest", ROOT / "database" / "phase2b" / "manifest.py")
manifest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(manifest)

HEADS = ("0034", "0097")  # the first registered head and the current one


def load(head: str) -> tuple[dict, int]:
    raw = (EVIDENCE / "captures" / f"{head}.cat.json").read_bytes()
    want = json.loads(manifest.VENUE_A.read_text(encoding="utf-8"))["heads"][head]["cat"]
    assert hashlib.sha256(raw).hexdigest() == want, f"{head}.cat.json is not venue A's capture"
    doc = json.loads(raw)
    assert doc["head"] == head
    return doc["cat"], doc["server_version_num"]


def problems(cat: dict, version: int, head: str) -> set:
    found, _ = verify.i10_problems(cat, version, head=head)
    return {p for _, _, p, _ in found}


def one(rows, **match) -> dict:
    hits = [r for r in rows if all(r[k] == v for k, v in match.items())]
    assert len(hits) == 1, (match, len(hits))
    return hits[0]


def oid(cat, name) -> int:
    return one(cat["roles"], name=name)["oid"]


def _trigger(cat, head):
    rel, name = sorted(verify.head_expectations(head).triggers)[0]
    return one(cat["triggers"], rel=rel, name=name)


# component -> [(label, perturb(cat, head), the problem code it must report)]
PERTURB = {
    "A1 function ACL": [
        ("extra EXECUTE grant", lambda c, h: c["function_acl"].append(
            {"args": "", "grantable": False, "grantee": "hyperchat_readonly", "name": "set_updated_at",
             "privilege": "EXECUTE"}), "function_acl:set_updated_at():hyperchat_readonly:EXECUTE"),
        ("revoked baseline grant", lambda c, h: c["function_acl"].remove(
            one(c["function_acl"], name="set_updated_at", grantee="hyperchat_app")),
         "function_acl_missing:set_updated_at():hyperchat_app"),
    ],
    "A2 migrator edge": [
        ("inherit_option true", lambda c, h: one(c["members"], member=oid(c, "hyperchat_migrator"),
                                                 role=oid(c, "hyperchat_owner")).update(inherit_option=True),
         "role_edge:hyperchat_migrator->hyperchat_owner"),
        ("set_option false", lambda c, h: one(c["members"], member=oid(c, "hyperchat_migrator"),
                                              role=oid(c, "hyperchat_owner")).update(set_option=False),
         "role_edge:hyperchat_migrator->hyperchat_owner"),
    ],
    "A3 function texts": [
        ("identity arguments", lambda c, h: one(c["functions"], name="set_updated_at").update(args="integer"),
         "function_attr:args"),
        ("return type", lambda c, h: one(c["functions"], name="set_updated_at").update(returns="void"),
         "function_attr:returns"),
        ("proconfig search_path", lambda c, h: one(c["functions"], name="set_updated_at").update(
            proconfig=["search_path=public, pg_temp"]), "search_path"),
    ],
    "A4 trigger pins": [
        ("tgtype", lambda c, h: _trigger(c, h).update(tgtype=_trigger(c, h)["tgtype"] ^ 2), "trigger_binding:type"),
        ("args", lambda c, h: _trigger(c, h).update(tgnargs=1, tgargs="7800"), "trigger_binding:args"),
        ("deferrable", lambda c, h: _trigger(c, h).update(deferrable=True), "trigger_binding:constraint"),
        ("constraint trigger", lambda c, h: _trigger(c, h).update(is_constraint=True), "trigger_binding:constraint"),
    ],
    "B1 schema public": [
        ("owner", lambda c, h: c.update(schema_owner="hyperchat_owner"), "ownership:schema_public"),
        ("extra ACL entry", lambda c, h: c["schema_acl"].append(
            {"grantable": False, "grantee": "hyperchat_readonly", "privilege": "CREATE"}),
         "schema_acl:schema_public:hyperchat_readonly:CREATE"),
    ],
    "B2 prosrc md5": [
        ("set_updated_at body", lambda c, h: one(c["functions"], name="set_updated_at").update(src="0" * 32),
         "body_drift"),
        ("donations_require_eligible_creator body", lambda c, h: one(
            c["functions"], name="donations_require_eligible_creator").update(src="0" * 32), "body_drift"),
    ],
    "B3 table and column ACL": [
        ("extra table privilege", lambda c, h: c["table_acl"].append(
            {"grantable": False, "grantee": "hyperchat_app", "privilege": "TRUNCATE", "rel": "donations"}),
         "table_acl:donations:hyperchat_app:TRUNCATE"),
        ("owner MAINTAIN revoked (PG17)", lambda c, h: c["table_acl"].remove(
            one(c["table_acl"], rel="donations", grantee="hyperchat_owner", privilege="MAINTAIN")),
         "table_acl_missing:donations:hyperchat_owner:MAINTAIN"),
        ("extra column privilege", lambda c, h: c["column_acl"].append(
            {"col": "id", "grantable": False, "grantee": "hyperchat_readonly", "privilege": "UPDATE",
             "rel": "donations"}), "column_acl:donations.id:hyperchat_readonly:UPDATE"),
    ],
    "B4 alembic_version": [
        ("owner", lambda c, h: one(c["relations"], rel="alembic_version").update(owner="hyperchat_migrator"),
         "ownership:alembic_version"),
    ],
}
CASES = [(h, comp, label, fn, code) for h in HEADS for comp, rows in PERTURB.items() for label, fn, code in rows]


@pytest.mark.parametrize("head", HEADS)
def test_pristine_catalog_has_no_structural_problem(head):
    cat, version = load(head)
    found, unverified = verify.i10_problems(cat, version, head=head)
    assert found == []
    # fail closed until Phase 2B closes: the components are still reported (baseline_unverified)
    assert unverified == [*([] if verify.I10_BASELINE_CONFIRMED else verify.I10_UNVERIFIED),
                          *verify.SKIPPED_COMPARISONS]
    assert unverified, "I10 must stay baseline_unverified until the second venue agrees"


@pytest.mark.parametrize("head,component,label,perturb,code", CASES,
                         ids=[f"{h}-{c.split()[0]}-{lbl}" for h, c, lbl, _, _ in CASES])
def test_each_component_detects_its_violation(head, component, label, perturb, code):
    cat, version = load(head)
    assert code not in problems(cat, version, head)  # fail-first: absent on the pristine catalog
    bad = copy.deepcopy(cat)
    perturb(bad, head)
    assert code in problems(bad, version, head)


def test_every_component_has_a_negative():
    assert [c.split()[0] for c in PERTURB] == ["A1", "A2", "A3", "A4", "B1", "B2", "B3", "B4"]


# ── the gate: Phase 2B closes only with a committed second venue that equals venue A ───────────────────────────────

def test_phase2b_stays_open_without_the_second_venue():
    assert verify.I10_BASELINE_CONFIRMED is False  # owner 2026-12-14: GitHub CI alone is not sufficient
    assert manifest.gate(verify.I10_BASELINE_CONFIRMED, verify.SKIPPED_COMPARISONS, verify.EXPECTED_HEADS) == []


def test_closing_requires_the_committed_second_venue():
    """Whenever the flag is True or the skip list empty, the committed venue-C manifest must equal venue A's."""
    assert manifest.gate(verify.I10_BASELINE_CONFIRMED, verify.SKIPPED_COMPARISONS, verify.EXPECTED_HEADS) == []
    if not manifest.VENUE_C.exists():  # today: closing is refused by the gate
        assert manifest.gate(True, (), verify.EXPECTED_HEADS)
        assert manifest.gate(False, (), verify.EXPECTED_HEADS)


def test_gate_compares_head_for_head(tmp_path):
    a = json.loads(manifest.VENUE_A.read_text(encoding="utf-8"))
    heads = tuple(a["heads"])
    c = tmp_path / "c.json"
    c.write_text(json.dumps(a), encoding="utf-8")
    assert manifest.gate(True, (), heads, venue_c=c) == []
    other = copy.deepcopy(a)
    other["heads"][heads[-1]]["cat"] = "0" * 64
    c.write_text(json.dumps(other), encoding="utf-8")
    assert manifest.gate(True, (), heads, venue_c=c) == [f"venue C {heads[-1]}: {other['heads'][heads[-1]]} != "
                                                         f"committed {a['heads'][heads[-1]]}"]
    del other["heads"][heads[0]]
    c.write_text(json.dumps(other), encoding="utf-8")
    assert f"venue C {heads[0]}: not captured" in manifest.gate(True, (), heads, venue_c=c)
    assert manifest.gate(True, (), (*heads, "9999"), venue_c=tmp_path / "absent.json")
    c.write_text(json.dumps(a), encoding="utf-8")
    assert manifest.gate(True, (), (*heads, "9999"), venue_c=c) == ["venue A lacks head 9999"]
