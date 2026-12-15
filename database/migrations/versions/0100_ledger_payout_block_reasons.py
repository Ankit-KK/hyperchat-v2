"""Admin ledger reads: the batch close's payout-block reasons, and the FX records' real settled marker.

Revision ID: 0100 (assigned by the owner 2026-12-15)
Revises: 0099

Read only. Replaces the bodies of two of 0093's readers (same signatures, same result columns); 0093, 0097 and 0098
are not edited. No table, role, trigger or new function.

* ledger_admin_summary(actor, streamer)
      excluded_reason  now what 0097's batch close would record: 0097 added payout_gate_closed and payout_block after
                       0090's three reasons, and 0093 still runs 0090's text, so a blocked creator read null. The CASE
                       and its payout_blocks_in_force lateral are taken from 0097's CLOSE_SQL at migration time.
                       Times as in the close: the account and FX at p_as_of, the gate and the blocks at now().
      payout_gate      new: 0084's payment_payout_gate() per provider (provider, ok, reasons). The close refuses a
                       whole batch while no provider's gate is open, which no creator's reason shows.
      payout_blocks    read at now(), as the close does (in this function p_as_of is now() too).
      unsettled_fx     see ledger_admin_fx.
* ledger_admin_fx(actor, streamer, limit)
      "settled" means 0098's ledger_fx_settlements record exists, the marker ledger_fx_unsettled reads since 0098. The
      fx_settlement_adjustment entry 0093 looked for is never written for a zero difference, so such a donation read
      unsettled for ever; an entry without a record no longer reads as settled.

The downgrade restores 0093's two bodies; nothing is stored.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0100"
down_revision = "0099"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:12]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_HERE = pathlib.Path(__file__).parent
_READS = _load(_HERE / "0093_ledger_admin_reads.py")
_CLOSE = _load(_HERE / "0097_ledger_payout_export.py").CLOSE_SQL
_ROLES = _load(_HERE.parent / "runtime_roles.py")
EVERYONE = _ROLES.everyone()
ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
SUMMARY, FX, FX_KIND = _READS.SUMMARY, _READS.FX, _READS.FX_KIND
REASONS = ("account_missing", "account_unverified", "fx_unreconciled", "payout_gate_closed", "payout_block")


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


def _cut(pattern: str) -> str:
    (found,) = re.findall(pattern, _CLOSE, re.S)
    return found


def _replace_fn(sql: str) -> str:
    return _once(sql, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")


EXCLUSION = _cut(r"CASE WHEN f\.o_account IS NULL.*? END(?= AS excluded_reason)")
BLOCKS = _cut(r"CROSS JOIN LATERAL \(SELECT count\(\*\) AS n, .*?payout_blocks_in_force\(p\.streamer_id, now\(\)\) i\) k")
assert [r for r in REASONS if f"THEN '{r}'" in EXCLUSION] == list(REASONS)

_FINGERPRINT = "LEFT JOIN LATERAL public.ledger_payout_account_fingerprint(p.streamer_id) f ON true"
_SUMMARY = _once(_replace_fn(_READS.SUMMARY_SQL), _READS.EXCLUSION, EXCLUSION)
_SUMMARY = _once(_SUMMARY, _FINGERPRINT, f"{_FINGERPRINT}\n          {BLOCKS}")
_SUMMARY = _once(_SUMMARY, "public.payout_blocks_in_force(p_streamer, p_as_of)",
                 "public.payout_blocks_in_force(p_streamer, now())")
_SUMMARY = _once(_SUMMARY, "'payout_blocks', v_blocks, ", """'payout_blocks', v_blocks,
            'payout_gate', (SELECT jsonb_agg(jsonb_build_object('provider', g.provider, 'ok', g.ok, 'reasons', g.reasons)
                                             ORDER BY g.provider) FROM public.payment_payout_gate() g),
            """)
_ENTRY = "SELECT 1 FROM public.ledger_entries l WHERE l.donation_id = f.donation_id"
_RECORD = "SELECT 1 FROM public.ledger_fx_settlements s WHERE s.donation_id = f.donation_id"
SUMMARY_SQL = _once(_SUMMARY, f"""{_ENTRY}
                                     AND l.entry_kind = '{FX_KIND}'""", _RECORD)
FX_SQL = _once(_replace_fn(_READS.FX_SQL), f"""{_ENTRY}
                              AND l.entry_kind = '{FX_KIND}'""", _RECORD)
FX_SQL = _once(FX_SQL, f"""{_ENTRY}
                                          AND l.entry_kind = '{FX_KIND}'""", _RECORD)
assert FX_KIND not in SUMMARY_SQL + FX_SQL

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        f text;
        t text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            FOREACH f IN ARRAY ARRAY['{SUMMARY}', '{FX}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        FOREACH t IN ARRAY ARRAY['public.ledger_entries', 'public.ledger_fx_provisional',
                                 'public.ledger_fx_settlements'] LOOP
            IF has_table_privilege('hyperchat_app', t, 'SELECT') THEN
                bad := bad || format('hyperchat_app SELECT on %s', t);
            END IF;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0100 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(SUMMARY_SQL)
    op.execute(FX_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {SUMMARY}, {FX} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SUMMARY}, {FX} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(_replace_fn(_READS.SUMMARY_SQL))
    op.execute(_replace_fn(_READS.FX_SQL))
