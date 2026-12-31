"""The replay and event functions apply the application's rules for reversed donations and repeated replays themselves
(REQ-P1, REQ-P2, REQ-P3; owner 2026-12-15).

Revision ID: 0149 (placeholder; 0149 is allocated and is taken at the merge)
Revises: 0140

Two bodies of 0054 are re-created (CREATE OR REPLACE: owner, signature, search path and grants stay), each judged after the
donation's row lock. Everything else is 0054's text.

* donation_audio_replay: a fully reversed donation is 'not_replayable'. A second replay of the same donation within
  COOLDOWN_SECONDS is 'replayed_just_now' and changes nothing. The limit per creator and hour stays.
* realtime_emit: every event about a fully reversed donation is refused (false, nothing written). The events without a
  donation (goal, leaderboard, settings) are not affected.

Fully reversed is app.payments.figures.FULLY_REVERSED: the whole captured amount. A partly reversed donation still
plays. The check is a statement of its own after the lock, because every writer of donation_reversals locks the donation
first: under READ COMMITTED, which the application uses, the later statement sees what the wait was for.

Downgrade restores 0054's bodies. There is nothing to refuse on: no row is written differently.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0149"
down_revision = "0140"
branch_labels = None
depends_on = None

COOLDOWN_SECONDS = 10  # app.obs.queue.REPLAY_COOLDOWN_SECONDS

(_path,) = pathlib.Path(__file__).parent.glob("0054_*.py")
_spec = importlib.util.spec_from_file_location("_hyperchat_0054_for_replay_rules", _path)
_M0054 = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_M0054)


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)


def _reversed(donation: str) -> str:
    """app.payments.figures.FULLY_REVERSED for the donation id `donation`."""
    return (f"EXISTS (SELECT 1 FROM public.donation_reversals fr WHERE fr.donation_id = {donation} "
            "AND fr.applied_reversed_paise >= fr.captured_paise)")


EMIT_0054 = _once(_M0054.EMIT_SQL, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")
REPLAY_0054 = _once(_M0054.REPLAY_SQL, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")

_LOCKED = "    v_streamer := d.streamer_id;\n"
EMIT_NEW = _once(EMIT_0054, _LOCKED, f"""    -- a statement of its own, after the row lock: the one above may have waited for the reversal
    IF {_reversed("d.id")} THEN
        RETURN false;
    END IF;
{_LOCKED}""")

_RATE = "    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:replay:' || p_streamer, 0));\n"
REPLAY_NEW = _once(REPLAY_0054, _RATE, f"""    -- statements of their own, after the row lock: the one above may have waited for the reversal or the other replay
    IF {_reversed("p_donation")} THEN
        RETURN 'not_replayable';
    END IF;
    IF EXISTS (SELECT 1 FROM public.moderation_actions m WHERE m.donation_id = p_donation AND m.action_type = 'replay'
               AND m.created_at > clock_timestamp() - interval '{COOLDOWN_SECONDS} seconds') THEN
        RETURN 'replayed_just_now';
    END IF;
{_RATE}""")


def upgrade() -> None:
    op.execute(EMIT_NEW)
    op.execute(REPLAY_NEW)


def downgrade() -> None:
    op.execute(EMIT_0054)
    op.execute(REPLAY_0054)
