"""AI sound effects and AI music inside the HyperSound option (owner decisions 2026-11-29).

Revision ID: 0047
Revises: 0046

A HyperSound donation picks one of three: a library sound (today's), an AI sound effect or AI music (ElevenLabs).
The typed "!sfx" / "!testmusic" commands in a text message are retired (app.audio.handlers).

* streamers: the creator's own switches, all on for new creators:
    hypersound_enabled   library sounds. Distinct from soundboard_enabled, which is the admin-set, step-up-guarded
                         Custom Soundboard eligibility (0037 stepup_guard_soundboard, 0044): no guard changes
    ai_sfx_enabled, ai_music_enabled
  their own minimums, NULL = the platform floor (app.public.pricing.PLATFORM_FLOORS_INR):
    ai_sfx_min_amount_inr    NULL or 50-10000      ai_music_min_amount_inr  NULL or 150-10000
  and the length the creator picks:
    ai_sfx_seconds           3-10, default 5       ai_music_seconds         5-30, default 10
* donations: ai_kind ('sfx' | 'music'), ai_prompt (1-500 characters, sanitised) and ai_seconds (the creator's length,
  snapshotted at checkout). The CHECK donations_ai_request keeps them all NULL or all set and, when set, refuses a
  message (as 0046: only a text donation carries one) and any other attachment, and the length outside its kind's
  range. No existing row has them, so no cutoff is needed. A CHECK, not a trigger: the PAY-15 verifier pins the
  donations trigger set (app.payments.verify.TRIGGER_PINS); added columns inherit the table grants (no column ACL).
* tts_moderation_audit gets a partial index on donation_id (blocked rows), for the dashboard's "blocked by
  moderation" flag.

Downgrade refuses while any donation carries an AI request (they are paid history); otherwise it drops the index, the
CHECK and the columns (a creator's switches, minimums and lengths are lost with them).
"""

from alembic import op

revision = "0047"
down_revision = "0046"
branch_labels = None
depends_on = None

# column -> (type and default, CHECK or None); etl.mapping.AI_SOUND_FROM_LEGACY must give legacy creators these defaults
STREAMER_COLUMNS = {
    "hypersound_enabled": ("boolean NOT NULL DEFAULT true", None),
    "ai_sfx_enabled": ("boolean NOT NULL DEFAULT true", None),
    "ai_music_enabled": ("boolean NOT NULL DEFAULT true", None),
    "ai_sfx_min_amount_inr": ("numeric", "ai_sfx_min_amount_inr BETWEEN 50 AND 10000"),
    "ai_music_min_amount_inr": ("numeric", "ai_music_min_amount_inr BETWEEN 150 AND 10000"),
    "ai_sfx_seconds": ("smallint NOT NULL DEFAULT 5", "ai_sfx_seconds BETWEEN 3 AND 10"),
    "ai_music_seconds": ("smallint NOT NULL DEFAULT 10", "ai_music_seconds BETWEEN 5 AND 30"),
}
DONATION_COLUMNS = ("ai_kind", "ai_prompt", "ai_seconds")
CHECK = "donations_ai_request"
INDEX = "tts_moderation_audit_blocked_donation_idx"


def upgrade() -> None:
    op.execute("ALTER TABLE public.streamers " + ", ".join(
        f"ADD COLUMN {column} {spec}" + (f" CONSTRAINT streamers_{column}_check CHECK ({check})" if check else "")
        for column, (spec, check) in STREAMER_COLUMNS.items()))
    op.execute("ALTER TABLE public.donations ADD COLUMN ai_kind text, ADD COLUMN ai_prompt text, "
               "ADD COLUMN ai_seconds smallint")
    op.execute(f"""
        ALTER TABLE public.donations ADD CONSTRAINT {CHECK} CHECK (
            (ai_kind IS NULL AND ai_prompt IS NULL AND ai_seconds IS NULL)
            -- every column NOT NULL first: a CHECK passes when its expression is NULL, so a partial row would slip by
            OR (ai_kind IS NOT NULL AND ai_prompt IS NOT NULL AND ai_seconds IS NOT NULL
                AND char_length(ai_prompt) BETWEEN 1 AND 500
                AND ((ai_kind = 'sfx' AND ai_seconds BETWEEN 3 AND 10)
                     OR (ai_kind = 'music' AND ai_seconds BETWEEN 5 AND 30))
                AND (message IS NULL OR message = '')
                AND voice_message_url IS NULL AND hypersound_url IS NULL AND media_url IS NULL))
    """)
    op.execute(f"CREATE INDEX {INDEX} ON public.tts_moderation_audit (donation_id) WHERE blocked")


def downgrade() -> None:
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.donations WHERE ai_kind IS NOT NULL) THEN
                RAISE EXCEPTION 'downgrade of 0047 stopped: donations carry AI sound requests (paid history)';
            END IF;
        END $$
    """)
    op.execute(f"DROP INDEX public.{INDEX}")
    op.execute(f"ALTER TABLE public.donations DROP CONSTRAINT {CHECK}, " +
               ", ".join(f"DROP COLUMN {c}" for c in DONATION_COLUMNS))
    op.execute("ALTER TABLE public.streamers " + ", ".join(f"DROP COLUMN {c}" for c in STREAMER_COLUMNS))
