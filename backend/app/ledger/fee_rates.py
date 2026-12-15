"""The one call that sets a creator's platform fee (L-FEE-1, migration 0067's ledger_creator_rate_set)."""


async def set_creator_rate(cur, streamer_id: str, fee_bp: int, effective_from, reason: str, actor_id: str
                           ) -> tuple[str, int | None]:
    """(result, rate id) on the caller's dict-row cursor, in its transaction: the caller has consumed the passkey grant
    there and rolls back on any result but 'set'. Before migration 0102 the database function accepts a
    missing grant while step-up enforcement is draft, and a start any time ahead: the caller must refuse both itself."""
    await cur.execute("SELECT o_result, o_rate_id FROM public.ledger_creator_rate_set(%s, %s, %s, %s, %s)",
                      (streamer_id, fee_bp, effective_from, reason, actor_id))
    row = await cur.fetchone()
    return row["o_result"], row["o_rate_id"]
