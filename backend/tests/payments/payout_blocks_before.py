"""TEST-ONLY. Migration 0150 reads the payment blocks once per payout step. Here are the functions as they were with one read
per creator: the blocks of one creator (0122), the batch close and the payment block of a batch (0150 before that change)."""

import functools
import hashlib
import importlib.util
import pathlib
from contextlib import contextmanager

from tests.integration import fixture_db
from tests.migrations_once import migration_files

VERSIONS = pathlib.Path(__file__).parents[3] / "database/migrations/versions"
BLOCKS, CLOSE, STAGE = "public.test_blocks_before", "public.test_close_before", "public.test_stage_before"
MD5 = {CLOSE: "c212ca61ae6b36a0987b065eb71e38f2", STAGE: "515dcb8c53d8d436a7366f835c438b53",
       BLOCKS: "bc2f19fef1a4bc62510320f33201ccc5"}  # as the verifier had them


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"blocks_before_{name[:4]}", VERSIONS / name)
    module = importlib.util.module_from_spec(spec)
    with migration_files():
        spec.loader.exec_module(module)
    return module


def _cut(text: str, start: str, end: str, new: str) -> str:
    assert text.count(start) == 1 and text.count(end) == 1, (start, end)
    return text[:text.index(start)] + new + text[text.index(end):]


def _body(text: str) -> str:
    return text.split("$$")[1]


@functools.cache  # the migrations load each other again and again: seconds, once per process
def before() -> dict[str, str]:
    now, shares = _load("0150_ledger_creator_reserves.py"), _load("0122_ledger_fx_final_shares.py")
    gate = "        IF NOT EXISTS (SELECT 1 FROM public.payment_payout_gate() g WHERE g.ok) THEN\n"
    close = _cut(now.CLOSE_SQL, "        v_blocks jsonb;\n", "    BEGIN\n", "")
    close = _cut(close, "        SELECT jsonb_agg(", "            RETURN QUERY SELECT 'payout_gate_closed'", gate)
    close = _cut(close, "            LEFT JOIN (SELECT i.creator,", "            WHERE p.as_of = p_as_of", """\
            CROSS JOIN LATERAL (SELECT count(*) AS n, COALESCE(bool_or(i.reason = 'gate_closed'), false) AS gate,
                                       COALESCE(bool_or(i.reason = 'fx_unreconciled'), false) AS fx
                                FROM public.payout_blocks_in_force(p.streamer_id, now()) i) k
""")
    stage = _cut(now.PAYMENT_BLOCK_SQL, "    DECLARE v_closed", "    BEGIN\n", "    DECLARE v text;\n")
    stage = _cut(stage, "        SELECT COALESCE(bool_or(", "            RETURN 'payout_gate_closed'", gate)
    old = _load("0097_ledger_payout_export.py").BLOCK_SQL
    stage = _cut(stage, "        RETURN CASE WHEN v_gate", "    END $$", _body(old)[_body(old).index("        -- shortcut"):-len("    END ")])
    texts = {BLOCKS: shares.BLOCKS_SQL, CLOSE: close, STAGE: stage}
    for name, text in texts.items():
        assert hashlib.md5(_body(text).encode()).hexdigest() == MD5[name], name  # the old text to the letter
    names = {"payout_blocks_in_force": BLOCKS, "ledger_payout_batch_close": CLOSE, "ledger_payout_batch_payment_block": STAGE}
    for name, text in texts.items():
        for real, own in names.items():
            text = text.replace(f"public.{real}(", f"{own}(")
        texts[name] = text
    return texts


@contextmanager
def installed():
    """The old functions beside the installed ones, under names of their own."""
    try:
        with fixture_db() as conn, conn.transaction():
            for text in before().values():
                conn.execute(text)
        yield
    finally:
        with fixture_db() as conn, conn.transaction():
            for name, args in ((CLOSE, "timestamptz"), (STAGE, "bigint"), (BLOCKS, "uuid, timestamptz")):
                conn.execute(f"DROP FUNCTION IF EXISTS {name}({args})")
