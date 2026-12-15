"""The calls behind a change of a creator's platform fee (L-FEE-1): is the database protected (migration 0102), and the
change itself (0067's ledger_creator_rate_set)."""

from pathlib import Path

PROTECTIONS = Path(__file__).with_name("fee_protections.sql").read_text(encoding="utf-8")
PROTECTED = "protected"


async def fee_protections(cur) -> str | None:
    """PROTECTED, or what is missing, on the caller's dict-row cursor in its transaction. Ask before every change and
    never keep the answer: a downgrade or a restore takes the protections away under a running process. Runtime roles
    cannot read alembic_version (0007), and a version proves nothing: the query reads the catalog itself."""
    row = await (await cur.execute(PROTECTIONS)).fetchone()
    return row and row["o_state"]


async def set_creator_rate(cur, streamer_id: str, fee_bp: int, effective_from, reason: str, actor_id: str
                           ) -> tuple[str, int | None]:
    """(result, rate id) on the caller's dict-row cursor, in its transaction: the caller has seen PROTECTED and consumed
    the passkey grant there, and rolls back on any result but 'set'."""
    await cur.execute("SELECT o_result, o_rate_id FROM public.ledger_creator_rate_set(%s, %s, %s, %s, %s)",
                      (streamer_id, fee_bp, effective_from, reason, actor_id))
    row = await cur.fetchone()
    return row["o_result"], row["o_rate_id"]
