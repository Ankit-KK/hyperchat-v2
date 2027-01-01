"""P1 snapshot proof: every registered head's I10 expectations and derived baselines, as canonical JSON.

The committed fixture (verify_head_snapshot_0034_0051.json) was generated from the verifier BEFORE 6a-2.11 (origin/main
c1e49a9, VERIFIER_VERSION 6a-2.10) with:

    git show c1e49a9:backend/app/payments/verify.py > <scratch>/verify_before.py
    python -B tests/payments/verify_head_snapshot.py <scratch>/verify_before.py tests/payments/<fixture>.json

(run from backend/). Its heads 0034-0050 have the same digests as the earlier 0034_0050 fixture, which was generated
from the verifier before P1 (988aa9f, 6a-2.9): P1 changed nothing there, and 0051 extends the proof. `before_fields`
reads either shape (pre-P1: a 3-tuple plus module constants; P1 on: an Expectations object).
verify_head_snapshot_0052.json pins head 0052 alone, generated from the 0052 verifier itself (its 0034-0051
expectations are proven unchanged by the fixture above):

    python -B tests/payments/verify_head_snapshot.py app/payments/verify.py tests/payments/verify_head_snapshot_0052.json 0052

test_verify_head_deltas_units builds the same fields from the current head_expectations() and compares them head by
head."""

import hashlib
import importlib.util
import json
import sys


def canonical(fields: dict) -> dict:
    """Plain JSON (sorted lists, string keys) of one head's fields, so before and after compare byte for byte."""
    def fn(e):
        return {"args": e["args"], "returns": e["returns"], "lanname": e["lanname"], "provolatile": e["provolatile"],
                "proconfig": list(e["proconfig"]) if e["proconfig"] is not None else None,
                "strict": bool(e.get("strict", False))}
    usage = sorted(fields.get("schema_usage", RUNTIME_ROLES))
    extra = {} if usage == sorted(RUNTIME_ROLES) else {"schema_usage": usage}  # 6a-2.13: only where it differs, so
    out = {**extra,  # every earlier head's snapshot stays byte-identical
        "functions": {n: fn(e) for n, e in sorted(fields["functions"].items())},
        "pins": dict(sorted(fields["pins"].items())),
        "triggers": {f"{r}.{t}": [f, timing, level, sorted(ev)]
                     for (r, t), (f, timing, level, ev) in sorted(fields["triggers"].items())},
        "definers": sorted(fields["definers"]),
        "fn_acls": {n: sorted(fields["fn_acls"].get(n, ())) for n in sorted(fields["functions"])},
        "table_acl": {str(m): sorted(map(list, acl)) for m, acl in sorted(fields["table_acl"].items())},
        "read_relations": sorted(fields["read_relations"]),
        "owned_relations": sorted(fields["owned_relations"]),
        "rights_relations": sorted(fields["rights_relations"]),
        "trigger_relations": sorted(fields["trigger_relations"]),
        "no_data_relations": sorted(fields["no_data_relations"]),
        "runtime_rights": {r: sorted(map(list, fields["runtime_rights"].get(r, ())))
                           for r in sorted(fields["rights_relations"]) if r != "donations"},
        "roles": {n: dict(sorted(a.items())) for n, a in sorted(fields["roles"].items())},
    }
    if fields.get("column_acl"):  # N12 (0054 on): absent while a head has none, so no earlier snapshot's bytes move
        out["column_acl"] = sorted(map(list, fields["column_acl"]))
    if fields.get("memberships"):  # Q-87 (0114 on), absent before for the same reason
        out |= {"memberships": sorted(map(list, fields["memberships"])), "owners": dict(sorted(fields["owners"].items())),
                "holdings": {r: sorted(map(list, h)) for r, h in sorted(fields["holdings"].items())}}
    return out


def digest(snap: dict) -> str:
    return hashlib.sha256(json.dumps(snap, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def before_fields(mod, head: str) -> dict:
    """A verifier's fields at one head. P1 and later (an Expectations object): its folded fields. Pre-P1:
    head_expectations' 3-tuple, plus the constants i10_problems applied at every head."""
    x = mod.head_expectations(head)
    if not isinstance(x, tuple):
        return {"functions": x.functions, "pins": x.pins, "triggers": x.triggers, "definers": x.definers,
                "fn_acls": x.fn_acls, "table_acl": {m: x.table_acl(m) for m in mod.TABLE_PRIVILEGES},
                "read_relations": x.read_relations, "owned_relations": x.owned_relations,
                "rights_relations": x.rights_relations, "trigger_relations": x.trigger_relations,
                "no_data_relations": x.no_data, "runtime_rights": x.runtime_rights, "roles": x.roles,
                **({"schema_usage": x.schema_usage} if hasattr(x, "schema_usage") else {}),
                "column_acl": getattr(x, "column_acl", frozenset()),
                **{k: getattr(x, k, None) for k in ("memberships", "holdings", "owners")}}
    fns, pins, triggers = x
    roles = {n: {"login": n != mod.OWNER, "inherit": False if n == mod.MIGRATOR else None} for n in mod.APP_ROLES}
    return {
        "functions": fns, "pins": pins, "triggers": triggers, "definers": mod.DEFINER_FUNCTIONS,
        "fn_acls": mod.FN_ACL_BASELINE, "table_acl": mod.TABLE_ACL_BASELINE,
        "read_relations": mod.READ_RELATIONS, "owned_relations": mod.OWNED_RELATIONS,
        "rights_relations": mod.RIGHTS_RELS, "trigger_relations": mod.TRIGGER_RELS, "no_data_relations": (),
        # the hard-coded rule (pre-P1 verify.py:1479 / 1488): app INSERT on the two evidence tables, nothing else
        "runtime_rights": {t: {("hyperchat_app", "INSERT")} for t in mod.APPEND_ONLY_EVIDENCE},
        "roles": roles,
    }


OWNER, MIGRATOR = "hyperchat_owner", "hyperchat_migrator"
PREDEFINED = {"pg_write_all_data": 4200, "pg_read_all_data": 6181, "pg_database_owner": 6171, "pg_monitor": 3373,
              "pg_read_all_settings": 3374}
VERSIONS = (150000, 170000)
RUNTIME_ROLES = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
                 "hyperchat_readonly")


def _tg(timing, level, events):
    bits = {"INSERT": 4, "DELETE": 8, "UPDATE": 16, "TRUNCATE": 32}
    return (1 if level == "ROW" else 0) | (2 if timing == "BEFORE" else 0) | sum(bits[e] for e in events)


def pristine(snap: dict, version: int) -> dict:
    """The migration-derived catalog a head's snapshot describes, as captured rows (the shape of
    test_verify_rev7_units.pristine, generalised to any head)."""
    oids = {n: 16400 + i for i, n in enumerate(snap["roles"])}
    opt = (lambda inherit: {"inherit_option": inherit, "set_option": True}) if version >= 160000 else (
        lambda inherit: {"inherit_option": None, "set_option": None})
    roles = [{"oid": 10, "name": "postgres", "super": True, "inherit": True, "login": True}]
    roles += [{"oid": oids[n], "name": n, "super": False, "login": a["login"],
               "inherit": True if a["inherit"] is None else a["inherit"]} for n, a in snap["roles"].items()]
    roles += [{"oid": o, "name": n, "super": False, "inherit": True, "login": False} for n, o in PREDEFINED.items()]
    for r in roles:
        r.update({k: False for k in ("createrole", "createdb", "replication", "bypassrls")})
    members = [{"member": oids[MIGRATOR], "role": oids[OWNER], "admin_option": False, **opt(False)},
               {"member": PREDEFINED["pg_monitor"], "role": PREDEFINED["pg_read_all_settings"], "admin_option": False,
                **opt(True)}]
    members += [{"member": oids[m], "role": oids[r], "admin_option": False, **opt(False)}
                for m, r in snap.get("memberships", [])]  # Q-87
    owners = snap.get("owners", {})
    # the writers' donations rights are their ACL entries (0007: INSERT / UPDATE / DELETE; 0059 drops DELETE)
    granted = {(g, p) for t, g, p in snap["table_acl"][str(version // 10000)] if t == "donations"}
    rights = [{"role": w, "rel": "donations", "priv": p} for w in ("hyperchat_app", "hyperchat_worker")
              for p in ("INSERT", "UPDATE", "DELETE") if (w, p) in granted]
    rights += [{"role": g, "rel": rel, "priv": p} for rel, gp in snap["runtime_rights"].items() for g, p in gp]
    rights += [{"role": x, "rel": "donations", "priv": "INSERT"} for x in (OWNER, "postgres", "pg_write_all_data")]
    fns = snap["functions"]
    everyone = ["public", "postgres", *snap["roles"], *PREDEFINED]
    fn_rights = [{"role": g, "name": n, "args": fns[n]["args"]} for n, gs in snap["fn_acls"].items() for g in
                 (everyone if "PUBLIC" in gs else gs)]
    mine = {n: e for n, e in fns.items() if n not in owners}  # 0114 takes the other owner's own EXECUTE away
    fn_rights += [{"role": OWNER, "name": n, "args": e["args"]} for n, e in mine.items()]
    acl = [{"name": n, "args": e["args"], "grantee": OWNER, "privilege": "EXECUTE", "grantable": False}
           for n, e in mine.items()]
    acl += [{"name": n, "args": fns[n]["args"], "grantee": g, "privilege": "EXECUTE", "grantable": False}
            for n, gs in snap["fn_acls"].items() for g in gs]
    runtime = snap.get("schema_usage", RUNTIME_ROLES)  # schema USAGE: 0007 RUNTIME and later runtime roles; 0053 adds
    return {
        "roles": roles, "members": members, "database_owner": OWNER,
        # 0029 creates payment_integrity_current as a view (a pre-6a-2.12 verifier ignores the kind)
        "relations": [{"rel": r, "kind": "v" if r in ("payment_integrity_current", "payment_payout_blocks", "payment_refund_queue",
                                                         "payment_evidence_rows", "payment_provider_current",
                                                         "payment_case_current", "provider_case_proofs") else "r",
                       "owner": OWNER,
                       "rls": False, "force_rls": False, "policy": False} for r in snap["read_relations"]],
        "schema_owner": "pg_database_owner",
        "table_rights": rights, "function_rights": fn_rights,
        # N12: a column grant is an effective column right where the table-level one is absent
        "column_rights": [{"role": g, "rel": r, "col": c, "priv": pv} for r, c, g, pv in snap.get("column_acl", [])
                          if pv in ("INSERT", "UPDATE", "REFERENCES")],
        "schema_create": [{"role": OWNER}, {"role": "postgres"}, {"role": "pg_database_owner"}],
        "function_acl": acl,
        "schema_acl": [{"grantee": g, "privilege": p, "grantable": False} for g, p in
                       sorted({("pg_database_owner", "CREATE"), ("pg_database_owner", "USAGE"),
                               *((r, "USAGE") for r in runtime)})],
        "table_acl": [{"rel": t, "grantee": g, "privilege": p, "grantable": False}
                      for t, g, p in snap["table_acl"][str(version // 10000)]],
        "column_acl": [{"rel": r, "col": c, "grantee": g, "privilege": pv, "grantable": False}
                       for r, c, g, pv in snap.get("column_acl", [])],
        "triggers": [{"rel": key.split(".")[0], "name": key.split(".")[1], "fn_schema": "public", "fn_name": fn,
                      "fn_args": "", "tgtype": _tg(timing, level, events), "enabled": "O", "tgnargs": 0, "tgargs": "",
                      "deferrable": False, "initdeferred": False, "is_constraint": False, "no_qual": True,
                      "update_cols": []} for key, (fn, timing, level, events) in snap["triggers"].items()],
        "rules": [],  # 6a-2.11: no rewrite rule is expected at any head (a pre-6a-2.11 verifier ignores the key)
        "functions": [{"schema": "public", "name": n, "args": e["args"], "returns": e["returns"],
                       "lanname": e["lanname"], "prokind": "f", "provolatile": e["provolatile"], "proparallel": "u",
                       "proisstrict": e["strict"], "proleakproof": False, "prosecdef": n in snap["definers"],
                       "proconfig": e["proconfig"], "owner": owners.get(n, OWNER), "src": snap["pins"].get(n, "unpinned"),
                       "no_bin": True} for n, e in fns.items()],
        "holdings": [{"role": r, "kind": k, "object": o, "col": c, "privilege": p, "grantable": False}
                     for r, rows in snap.get("holdings", {}).items() for k, o, c, p in rows],
    }


def probes(snap: dict, version: int) -> dict:
    """name -> catalog: the pristine one, and one probe per scoped object that injects every runtime grant (table
    rights, column rights, explicit table ACLs, function EXECUTE), flips a role attribute, a function's SECURITY
    DEFINER / STRICT flag, or a relation's owner. The pre-P1 verdict on each is the behaviour P1 must keep."""
    import copy
    base = pristine(snap, version)
    grantees = ["public", *(n for n in snap["roles"] if n != OWNER)]
    tprivs = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
    out = {"pristine": base}

    def probe(name, change):
        cat = copy.deepcopy(base)
        change(cat)
        out[name] = cat
    for rel in snap["rights_relations"]:
        probe(f"rights:{rel}", lambda c, rel=rel: c["table_rights"].extend(
            {"role": g, "rel": rel, "priv": p} for g in grantees for p in tprivs[1:]))
        probe(f"cols:{rel}", lambda c, rel=rel: c["column_rights"].extend(
            {"role": g, "rel": rel, "col": "c", "priv": p} for g in grantees for p in ("INSERT", "UPDATE", "REFERENCES")))
        probe(f"tacl:{rel}", lambda c, rel=rel: c["table_acl"].extend(
            {"rel": rel, "grantee": g, "privilege": p, "grantable": False}
            for g in grantees if g != "public" for p in tprivs[:4]
            if not any((x["rel"], x["grantee"], x["privilege"]) == (rel, g, p) for x in c["table_acl"])))
    for rel in snap["read_relations"]:
        probe(f"owner:{rel}", lambda c, rel=rel: [r.update(owner="postgres") for r in c["relations"] if r["rel"] == rel])
    for n in snap["roles"]:
        for attr in ("login", "inherit"):
            probe(f"{attr}:{n}", lambda c, n=n, attr=attr: [r.update({attr: not r[attr]}) for r in c["roles"]
                                                            if r["name"] == n])
        probe(f"drop:{n}", lambda c, n=n: c.update(roles=[r for r in c["roles"] if r["name"] != n]))
    for n, e in snap["functions"].items():
        probe(f"exec:{n}", lambda c, n=n, e=e: (
            c["function_rights"].extend({"role": g, "name": n, "args": e["args"]} for g in grantees),
            c["function_acl"].extend({"name": n, "args": e["args"], "grantee": g, "privilege": "EXECUTE",
                                      "grantable": False} for g in grantees if g != "public")))
        for col in ("prosecdef", "proisstrict"):
            probe(f"{col}:{n}", lambda c, n=n, col=col: [r.update({col: not r[col]}) for r in c["functions"]
                                                         if r["name"] == n])
    return out


def behaviour(i10_problems, snap: dict, head: str) -> dict:
    """{version: {probe: sorted problems}} under one verifier's i10_problems; "unverified" holds the pristine
    catalog's unverified components, and a probe whose list differs from it is stored as {probe}:unverified."""
    out = {}
    for v in VERSIONS:
        seen, base = {}, None
        for name, cat in probes(snap, v).items():
            found, unverified = i10_problems(cat, v, head=head)
            seen[name] = sorted(f"{k}|{e}|{p}" for k, e, p, _ in found)
            base = list(unverified) if base is None else base  # "pristine" comes first
            if list(unverified) != base:
                seen[f"{name}:unverified"] = list(unverified)
        out[str(v)] = {"unverified": base, "probes": seen}
    return out


def main(verify_path: str, out_path: str, *only: str) -> None:
    """only: the heads to write (default every registered head)."""
    spec = importlib.util.spec_from_file_location("verify_before", verify_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    heads, snapshots, verdicts, stored = {}, {}, {}, {}
    for h in only or mod.EXPECTED_HEADS:  # identical content is stored once, by digest
        snap = canonical(before_fields(mod, h))
        seen = behaviour(mod.i10_problems, snap, h)
        heads[h] = digest(snap)
        verdicts[h] = digest(seen)
        snapshots[heads[h]] = snap
        stored[verdicts[h]] = seen
    snap = {"verifier_version": mod.VERIFIER_VERSION, "heads": heads, "snapshots": snapshots,
            "behaviour_heads": verdicts, "behaviours": stored}
    with open(out_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(snap, f, indent=1, sort_keys=True)
        f.write("\n")


if __name__ == "__main__":
    sys.path.insert(0, ".")  # backend/: the module under test imports app.*
    main(*sys.argv[1:])
