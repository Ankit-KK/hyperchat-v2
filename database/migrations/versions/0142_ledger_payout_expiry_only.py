"""Payout batches: record an expiry on its own, with every provider's gate closed, and release nothing.
Draft: deployment, and every execution on DEV or production, needs its own go.

Revision ID: 0142 (allocated by the owner 2026-12-23)
Revises: 0141

The payout run records an expiry and voids the batch's instructions in one step, and it stops before that step while
every gate is closed. So an overdue batch stays without its record for as long as the gates are closed.

* ledger_payout_expire_batches(): new, no arguments, EXECUTE hyperchat_ledger only. It writes the event 'expired' for each
  batch past its window, by 0097's own condition, and nothing else: no void, instruction, manifest, export or ledger row.
  It neither reads nor needs a gate, because it does nothing a gate protects. It takes the payout lock first, as every
  payout action does; a second call finds nothing; the unique ending event is the second barrier.
* ledger_payout_walk_prepare: calls it, so there is one expiry rule, and then voids the instructions of EVERY expired
  batch that are not voided yet, also of a batch expired earlier. 0097's text voided only what it expired itself. Its
  signature, rights and result stay; with an open gate a run does the same as before.

THE AMOUNTS (accepted by the owner 2026-12-23): between the expiry and the next payout run with an open gate they stay
deducted from the creator's payable balance. They are not lost: the run voids each instruction once (one void per
instruction, the table's primary key), and only then does the amount count as owed again.

No table, role, trigger, table right or stored row changes. There is no timer, API route or button.

The downgrade refuses while an expired batch has an instruction that is not voided: 0097's text would never void it.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0142"
down_revision = "0141"
branch_labels = None
depends_on = None


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:12]}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _between(text: str, start: str, end: str) -> tuple[str, str, str]:
    """(before start, start up to end, end and after)."""
    assert text.count(start) == 1 and text.count(end) == 1, (start, end)
    i, j = text.index(start), text.index(end)
    return text[:i], text[i:j], text[j:]


_HERE = pathlib.Path(__file__).parent
_EXPORT = _load(_HERE / "0097_ledger_payout_export.py")
_ROLES = _load(_HERE.parent / "runtime_roles.py")
EVERYONE = _ROLES.everyone()
ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
RUNNER = "hyperchat_ledger"  # NOLOGIN: it already runs the payout run's functions
EXPIRE = "public.ledger_payout_expire_batches()"
PREPARE = "public.ledger_payout_walk_prepare(timestamp with time zone)"

# 0097's loop: its condition becomes the new function's, and the loop becomes one call and one void statement
_BEFORE, _LOOP, _AFTER = _between(_EXPORT.PREPARE_SQL, "        FOR v_stale IN\n",
                                  "        INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason)\n"
                                  "            SELECT p.id, 'never batched")
_, _OVERDUE, _ = _between(_LOOP, "FROM public.ledger_payout_batches b\n", "        LOOP\n")

EXPIRE_SQL = f"""
    CREATE FUNCTION public.ledger_payout_expire_batches() RETURNS integer
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_expired integer;
    BEGIN
        PERFORM public.ledger_payout_lock();
        INSERT INTO public.ledger_payout_batch_events (batch_id, event)
            SELECT b.id, 'expired' {_OVERDUE.rstrip()};
        GET DIAGNOSTICS v_expired = ROW_COUNT;
        RETURN v_expired;
    END $$
"""

PREPARE_SQL = _EXPORT._once(_EXPORT._once(_BEFORE, "        v_stale record;\n", ""),
                            "        v_expired integer := 0;\n", "        v_expired integer;\n") + """\
        v_expired := public.ledger_payout_expire_batches();
        INSERT INTO public.ledger_payout_instruction_voids (instruction_id, reason)
            SELECT l.instruction_id, 'payout batch ' || l.batch_id || ' expired before it was exported'
            FROM public.ledger_payout_batch_events e
            JOIN public.ledger_payout_batch_lines l ON l.batch_id = e.batch_id AND l.excluded_reason IS NULL
            WHERE e.event = 'expired'
              AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v
                              WHERE v.instruction_id = l.instruction_id);
""" + _AFTER

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        f text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            FOREACH f IN ARRAY ARRAY['{EXPIRE}', '{PREPARE}'] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = '{RUNNER}') THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0142 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""

DOWNGRADE_CHECK_SQL = """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e
                   JOIN public.ledger_payout_batch_lines l ON l.batch_id = e.batch_id AND l.excluded_reason IS NULL
                   WHERE e.event = 'expired' AND NOT EXISTS (
                       SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = l.instruction_id)) THEN
            RAISE EXCEPTION 'downgrade of 0142 refused: the amounts of an expired payout batch are still held, and the '
                            'earlier payout run would never give them back (run the payout run with an open gate first)';
        END IF;
    END $$
"""


def upgrade() -> None:
    op.execute(EXPIRE_SQL)
    op.execute(f"REVOKE ALL ON FUNCTION {EXPIRE} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {EXPIRE} TO {RUNNER}")
    op.execute(PREPARE_SQL)  # a replaced function keeps its owner and grants
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(DOWNGRADE_CHECK_SQL)
    op.execute(_EXPORT.PREPARE_SQL)
    op.execute(f"DROP FUNCTION {EXPIRE}")
