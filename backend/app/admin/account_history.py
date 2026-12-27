"""The record of an account change (18.11, migration 0114), written in the transaction of the change itself: if it
cannot be written the change fails too. The database decides who is named: the step-up grant's user, or, for an action
without a grant, the caller when their session is a live administrator's. Ids, codes and counts only."""

from app.auth.dependencies import CurrentUser


async def record(cur, by: CurrentUser, action: str, subject_id: str, *, related_id: str | None = None,
                 fields: list[str] | None = None, role: tuple[str, str] = (None, None),
                 active: tuple[bool, bool] = (None, None), sessions: int | None = None) -> None:
    """`role` and `active` are (old, new), given only when that field changed. Call it after the change succeeded and
    never for a refused or unchanged request."""
    await cur.execute("SELECT public.admin_account_record(%s, %s, %s, %s, %s, %s::text[], %s, %s, %s, %s, %s)",
                      (action, by.user.id, by.session.id, subject_id, related_id, fields, *role, *active, sessions))
