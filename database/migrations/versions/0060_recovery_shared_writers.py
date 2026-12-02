"""Recovery writes its realtime and job follow-ups through 0054's hardened writers (audit task T37, owner
2026-12-02).

Revision ID: 0060
Revises: 0059

0053's payment_recover_captured wrote the follow-ups of a recovered payment (realtime new-donation, goal-progress,
leaderboard-updated; jobs moderator_notify, donation_audio) as direct INSERTs into realtime_outbox and jobs, a copy of
what the API wrote then. 0054 moved every such write behind realtime_emit and job_enqueue, which re-check the event
or job against the paid donation (allow-lists, once-per-donation, eligibility), and the API's webhook completion
(PaymentRepository._completed) calls them. The recovery definer still carried its own copy, marked "replaced by 0054's
shared writers". This migration re-creates payment_recover_captured (CREATE OR REPLACE: owner, search path and ACL
unchanged) from 0053's body with exactly that block replaced by the writer calls, in the API's order: new-donation;
moderator_notify (delay AUDIO_DELAY_SECONDS when auto-approved, else 0); when auto-approved donation_audio,
goal-progress and leaderboard-updated.

Nothing else changes: the checks, refusals, single-operator lock, hourly rate, enhanced review, the payment_recovered
and payment_recovery_refused alerts (system_alert_record deliberately excludes those kinds: only this definer observes
them) and the payment_recovery_events audit row are 0053's text. hyperchat_payrecovery gains no right: the definer calls
the writers as the owner; the role still holds EXECUTE on payment_recover_captured only.

The writers' own rules now apply to recovery as they do to a late webhook: no new-donation event for a donation
created 7 or more days ago (the outbox keeps 7 days, so once-per-donation is provable only within them) and no
moderator_notify job for one created 30 or more days ago (the queue keeps finished jobs 30 days). Recovery has no
upper age bound, so both are reachable; the donation is still completed, credited, audited and alerted (coordinator
2026-12-02: accepted as webhook parity). A pending one still appears in the dashboard's moderation queue, which has no
age bound. So the operator knows when no OBS alert fired and no moderator was pinged, the payment_recovered alert (and
the function's result) now carries new_donation_event written / skipped_retention and moderator_notify queued /
skipped_retention. No alert kind is added.

Downgrade restores 0053's body. There is no evidence to refuse on: the rows either body writes are the same.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0060"
down_revision = "0059"
branch_labels = None
depends_on = None


def _sibling(name: str) -> types.ModuleType:
    """An earlier migration module (the source of the body this one changes and its downgrade restores)."""
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_recovery_writers", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_M0053 = _sibling("0053")
AUDIO_DELAY_SECONDS = _M0053.AUDIO_DELAY_SECONDS  # rules.AUDIO_DELAY_SECONDS
_CREATE = "CREATE FUNCTION public.payment_recover_captured("
assert _M0053.RECOVER_SQL.count(_CREATE) == 1
RECOVER_0053 = _M0053.RECOVER_SQL.replace(_CREATE, "CREATE OR REPLACE FUNCTION public.payment_recover_captured(")

_START = "            -- the follow-ups of a webhook completion (PaymentRepository: outbox.emit, jobs.enqueue), as their SQL."
_END = "            -- the off-host record (Discord, through the worker's alert loop)"
_a, _b = RECOVER_0053.index(_START), RECOVER_0053.index(_END)
assert RECOVER_0053.count(_START) == RECOVER_0053.count(_END) == 1 and _a < _b
_INLINE = RECOVER_0053[_a:_b]
assert _INLINE.count("INSERT INTO public.realtime_outbox") == 2 and _INLINE.count("INSERT INTO public.jobs") == 2
# no revision number in the body: its md5 is the verifier's pin
_WRITERS = f"""            -- the follow-ups of a webhook completion through 0054's shared writers, in the API's order
            -- (PaymentRepository._completed); each re-checks its event or job against the paid donation
            v_emitted := public.realtime_emit(r.streamer_id, 'new-donation', r.id, '{{}}'::jsonb);
            v_notify := public.job_enqueue('moderator_notify', r.id::text,
                pg_catalog.jsonb_build_object('donation_id', r.id::text),
                CASE WHEN v_auto THEN {AUDIO_DELAY_SECONDS} ELSE 0 END);
            IF v_auto THEN
                PERFORM public.job_enqueue('donation_audio', r.id::text,
                    pg_catalog.jsonb_build_object('donation_id', r.id::text), 0);
                PERFORM public.realtime_emit(r.streamer_id, 'goal-progress', NULL, '{{}}'::jsonb);
                PERFORM public.realtime_emit(r.streamer_id, 'leaderboard-updated', NULL, '{{}}'::jsonb);
            END IF;
"""
RECOVER_NEW = RECOVER_0053[:_a] + _WRITERS + RECOVER_0053[_b:]


def _replace_once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old
    return text.replace(old, new)


# the operator learns from the payment_recovered alert (and the CLI from the result) when the writers' retention rules
# skipped the dashboard event or the moderator notification: then no OBS alert fired and no moderator was pinged
_SKIPPED = ("'new_donation_event', CASE WHEN v_emitted THEN 'written' ELSE 'skipped_retention' END, "
            "'moderator_notify', CASE WHEN v_notify IS NOT NULL THEN 'queued' ELSE 'skipped_retention' END")
RECOVER_NEW = _replace_once(RECOVER_NEW, "v_enhanced boolean := false; v_auto boolean := false;",
                            "v_enhanced boolean := false; v_auto boolean := false; v_emitted boolean; v_notify uuid;")
RECOVER_NEW = _replace_once(RECOVER_NEW, "'enhanced_review', v_enhanced::text,",
                            f"'enhanced_review', v_enhanced::text, {_SKIPPED},")
RECOVER_NEW = _replace_once(
    RECOVER_NEW, "'auto', v_auto, 'enhanced_review', v_enhanced));",
    f"'auto', v_auto, 'enhanced_review', v_enhanced)\n            || CASE WHEN v_result = 'recovered' "
    f"THEN pg_catalog.jsonb_build_object({_SKIPPED}) ELSE '{{}}'::jsonb END);")


def upgrade() -> None:
    op.execute(RECOVER_NEW)  # CREATE OR REPLACE: the follow-ups through realtime_emit / job_enqueue


def downgrade() -> None:
    op.execute(RECOVER_0053)  # restore 0053's body (no evidence to refuse on: the rows written are the same)
