"""A passkey for confirming a queued refund and for resolving a captured payment (Q-111, SR-C1-8; P-15).
Draft: merge and deployment need their own go.

Revision ID: 0134
Revises: 0123 (local draft; the number is reserved, the parent is set when the migrations before it are merged)

No money moves in either action, before or after. Both record what an administrator did at the provider.

* payment.refund.confirm and payment.capture.resolve, on payment:<payment id>. Both bind the exact case, read here from
  its own rows and never from the caller: alert_id, provider, account, order_id, donation_id, amount_minor, currency,
  refunded_minor (what signed evidence shows as refunded). A value that is not known is bound as null, never as 0. The
  outcome is bound too: reference and reason, or resolution and refund_id.
* payment_refund_confirm(payment, reason, reference): 0076's checks without its administrator argument. The administrator
  is the grant's user, active in this transaction. The four-argument function is dropped.
* Both check the administrator and the approval's own session again directly before the write (owner 2026-12-23), after
  every other lock: user row, then session row, FOR SHARE, then a new statement asks active, admin role, not revoked,
  neither expiry reached by the clock. A revocation at the same time is waited for and seen, or waits itself. Only READ
  COMMITTED gives that, so another isolation level is an error. This change does not claim
  complete protection against concurrent changes; the documented limits are in the internal design record. No exception for a session this transaction
  ends: neither action ends one.
* payment_capture_resolve(payment, resolution, refund_id): the resolution's own writer, hyperchat_app only. It writes the
  same append-only alert row as before, plus grant_id, and keeps the hourly limit (now a refusal of its own, since a
  refused call is rolled back whole).
* system_alert_record no longer knows captured_without_donation_resolved: payment_capture_resolve is its only writer.
* No grant is a refusal in draft enforcement too. A refusal is a result and not an error: the caller rolls back, which
  returns the grant unspent.
* Beyond the passkey (coordinator 2026-12-22, reported to the owner): a payment whose refund is already confirmed is not
  resolved as well, which could contradict the confirmation.
* Both take both advisory locks of a payment, refund first, so a confirmation and a resolution cannot pass each other.
* payment_refund_queue shows the provider account; payment_refund_confirmations keeps the grant (null: from before 0134,
  not proven).
Downgrade refuses (changing nothing) while a confirmation or resolution with a grant exists.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0134"
down_revision = "0123"
branch_labels = None
depends_on = None
HERE = pathlib.Path(__file__).resolve()


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:13]}_for_0134", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain (0099's rule)."""
    for path in sorted(HERE.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] < revision and re.search(r"^ACTIONS = ", path.read_text(encoding="utf-8"), re.M):
            return tuple(_load(path).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


EVERYONE = _load(HERE.parents[1] / "runtime_roles.py").everyone()
_M54 = _load(HERE.with_name("0054_launch_hardening.py"))
_M65 = _load(HERE.with_name("0065_exchange_rates_writer.py"))
_M76 = _load(HERE.with_name("0076_donation_intents_attempts.py"))
OLD_ACTIONS = _previous_actions()
CONFIRM_ACTION, RESOLVE_ACTION = "payment.refund.confirm", "payment.capture.resolve"
ACTIONS = OLD_ACTIONS + (CONFIRM_ACTION, RESOLVE_ACTION)  # app.stepup.canonical.ACTIONS
KIND = "captured_without_donation_resolved"  # app.alerts.RESOLVED_KIND
RESOLUTIONS = _M54.RESOLVE_REASONS
SOURCE, SEVERITY = _M54.ALERT_KINDS[KIND]

SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
VIEW = "public.payment_refund_queue"
CONFIRM = "public.payment_refund_confirm(text, text, text)"
RESOLVE = "public.payment_capture_resolve(text, text, text)"

QUEUE_SQL = _once(_once(_M76.QUEUE_SQL, "CREATE VIEW", "CREATE OR REPLACE VIEW"),
                  "           AS evidence_overdue\n",
                  "           AS evidence_overdue,\n           a.context ->> 'account' AS account\n")

# what both actions bind: the case as this database holds it, every key always present
_CASE = """'account', q.account, 'alert_id', q.alert_id, 'amount_minor', q.captured_paise,
            'currency', q.currency, 'donation_id', q.donation_id, 'order_id', q.order_id, 'provider', q.provider,
            'refunded_minor', q.refunded_paise::bigint"""
_LOCKS = """PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:refund:' || p_payment_id, 0));
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:captured-without-donation:' || p_payment_id, 0));
        SELECT * INTO q FROM public.payment_refund_queue WHERE payment_id = p_payment_id
        ORDER BY alerted_at, alert_id LIMIT 1;"""


# Both for a function that writes on a passkey approval (owner 2026-12-23): the first at its start, the second directly
# before its first write, after every other lock and check. The session is the approval's own, never another one of the
# same administrator. The two share locks conflict with every revocation, role change and deactivation, and the check is
# a statement of its own, so it reads what was committed while they were waited for. clock_timestamp(): an expiry during
# such a wait counts too.
READ_COMMITTED = """IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'an action approved with a passkey runs at READ COMMITTED only'
                USING ERRCODE = 'invalid_transaction_state';
        END IF;"""


def same_session(refuse: str) -> str:
    """Needs v_actor and v_session, the user and session of the claimed grant."""
    return f"""PERFORM 1 FROM public.users u WHERE u.id = v_actor FOR SHARE;
        PERFORM 1 FROM public.sessions live WHERE live.id = v_session FOR SHARE;
        IF NOT EXISTS (SELECT 1 FROM public.users u JOIN public.sessions live ON live.user_id = u.id
                       WHERE u.id = v_actor AND live.id = v_session AND u.role = 'admin' AND u.is_active
                         AND live.revoked_at IS NULL AND live.idle_expires_at > pg_catalog.clock_timestamp()
                         AND live.absolute_expires_at > pg_catalog.clock_timestamp()) THEN
            {refuse}
        END IF;"""


def _approval(action: str, outcome: str, anchor: str) -> str:
    return f"""v_grant := public.stepup_authorize('{action}', 'payment:' || p_payment_id, jsonb_build_object(
            {_CASE},
            {outcome}), '{anchor}');
        IF v_grant IS NULL THEN  -- draft enforcement, no grant: never the legacy path here
            {_refuse_row("step_up_required")}
        END IF;
        SELECT g.user_id, g.session_id INTO v_actor, v_session FROM public.stepup_grants g WHERE g.id = v_grant;"""


def _refuse_row(result: str) -> str:
    return f"RETURN QUERY SELECT '{result}'::text, NULL::uuid, NULL::timestamptz, NULL::uuid; RETURN;"


_RETURNS = "RETURNS TABLE (o_result text, {} uuid, o_created_at timestamptz, o_actor uuid)"

CONFIRM_SQL = f"""
    CREATE FUNCTION public.payment_refund_confirm(p_payment_id text, p_reason text, p_reference text)
    {_RETURNS.format("o_confirmation_id")}
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE q record; v_reason text := btrim(p_reason); v_grant uuid; v_actor uuid; v_session uuid; v_id uuid; v_at timestamptz;
    BEGIN
        {READ_COMMITTED}
        IF COALESCE(char_length(v_reason), 0) NOT BETWEEN 1 AND 500 OR p_payment_id IS NULL
           OR NOT (p_payment_id ~ '{_M76.PAY_ID["razorpay"]}' OR p_payment_id ~ '{_M76.PAY_ID["stripe"]}') THEN
            {_refuse_row("bad_request")}
        END IF;
        {_LOCKS}
        IF NOT FOUND THEN
            {_refuse_row("not_found")}
        ELSIF q.state <> 'queued' THEN  -- confirmed or resolved already, or signed refund evidence exists
            {_refuse_row("not_queued")}
        END IF;
        IF NOT COALESCE((q.provider = 'razorpay' AND p_payment_id ~ '{_M76.PAY_ID["razorpay"]}'
                         AND p_reference ~ '{_M76.REFUND_REF["razorpay"]}')
                        OR (q.provider = 'stripe' AND p_payment_id ~ '{_M76.PAY_ID["stripe"]}'
                            AND p_reference ~ '{_M76.REFUND_REF["stripe"]}'), false) THEN
            {_refuse_row("bad_reference")}
        END IF;
        {_approval(CONFIRM_ACTION, "'reason', v_reason, 'reference', p_reference",
                   "payment_refund_confirmations.insert")}
        {same_session(_refuse_row("not_authorized"))}
        INSERT INTO public.payment_refund_confirmations (alert_id, provider, payment_id, refund_reference, reason,
                                                         actor_user_id, grant_id)
        VALUES (q.alert_id, q.provider, p_payment_id, p_reference, v_reason, v_actor, v_grant)
        RETURNING id, created_at INTO v_id, v_at;
        RETURN QUERY SELECT 'confirmed'::text, v_id, v_at, v_actor;
    END $$
"""

RESOLVE_SQL = f"""
    CREATE FUNCTION public.payment_capture_resolve(p_payment_id text, p_resolution text, p_refund_id text)
    {_RETURNS.format("o_resolution_id")}
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE q record; v_grant uuid; v_actor uuid; v_session uuid; v_id uuid; v_at timestamptz;
    BEGIN
        {READ_COMMITTED}
        IF COALESCE(p_payment_id !~ '{_M76.PAY_ID["razorpay"]}' OR p_resolution NOT IN {_M54._lit(RESOLUTIONS)}, true)
           OR (p_resolution = 'refunded') <> (p_refund_id IS NOT NULL)
           OR p_refund_id !~ '{_M76.REFUND_REF["razorpay"]}' THEN
            {_refuse_row("bad_request")}
        END IF;
        {_LOCKS}
        IF NOT FOUND OR q.resolved_at IS NOT NULL THEN  -- a resolution only of an open capture
            {_refuse_row("not_found")}
        ELSIF q.operator_confirmed_at IS NOT NULL THEN  -- its refund is confirmed: no second, possibly contrary record
            {_refuse_row("already_confirmed")}
        END IF;
        {_approval(RESOLVE_ACTION, "'refund_id', p_refund_id, 'resolution', p_resolution",
                   "system_alerts.capture_resolved")}
        PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:alert-rate:{KIND}', 0));
        IF (SELECT count(*) FROM public.system_alerts a WHERE a.source = '{SOURCE}'
            AND a.created_at > now() - interval '1 hour' AND a.context ->> 'kind' = '{KIND}')
           >= {_M54.CAPTURE_RATE_PER_HOUR} THEN
            {_refuse_row("rate_limited")}
        END IF;
        {same_session(_refuse_row("not_authorized"))}
        INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('{SOURCE}', '{SEVERITY}', p_resolution, jsonb_strip_nulls(jsonb_build_object('kind', '{KIND}',
            'payment_id', p_payment_id, 'reason', p_resolution, 'actor_user_id', v_actor, 'refund_id', p_refund_id,
            'grant_id', v_grant)))
        RETURNING id, created_at INTO v_id, v_at;
        RETURN QUERY SELECT 'resolved'::text, v_id, v_at, v_actor;
    END $$
"""

# system_alert_record without the resolution: 0065's body (the newest) minus the kind, its limit and its own checks
RECORD_BEFORE = _M65.ALERT_RECORD_NEW
_body = RECORD_BEFORE
for _then in (SOURCE, SEVERITY):
    _body = _once(_body, f" WHEN '{KIND}' THEN '{_then}'", "")
_body = _once(_body, f"""CASE WHEN p_kind = '{KIND}' THEN {_M54.CAPTURE_RATE_PER_HOUR}
                            ELSE {_M54.RATE_PER_HOUR} END;
    v_payment text := v_context ->> 'payment_id';""", f"{_M54.RATE_PER_HOUR};")
_start = _body.index(f"    IF p_kind = '{KIND}' THEN\n")
RECORD_AFTER = _body[:_start] + _body[_body.index("    PERFORM pg_advisory_xact_lock(hashtextextended('hyperchat:alert-rate:'"):]
assert KIND not in RECORD_AFTER and "v_payment" not in RECORD_AFTER


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute("ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check CHECK (action IN ("
               + ", ".join(f"'{a}'" for a in actions) + f")){'' if valid else ' NOT VALID'}")


def _only_the_app(*functions: str) -> None:
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(functions)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(functions)} TO hyperchat_app")


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute("ALTER TABLE public.payment_refund_confirmations ADD COLUMN grant_id uuid UNIQUE")
    op.execute(QUEUE_SQL)  # one column added at the end: owner and grants stay
    op.execute(f"DROP FUNCTION {_M76.CONFIRM}")
    op.execute(CONFIRM_SQL)
    op.execute(RESOLVE_SQL)
    op.execute(RECORD_AFTER)  # CREATE OR REPLACE: owner, search path and grants stay 0054's
    _only_the_app(CONFIRM, RESOLVE)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM public.payment_refund_confirmations WHERE grant_id IS NOT NULL)
               OR EXISTS (SELECT 1 FROM public.system_alerts WHERE context ->> 'kind' = '{KIND}' AND context ? 'grant_id')
            THEN
                RAISE EXCEPTION 'downgrade of 0134 stopped: refund confirmations or resolutions approved with a passkey '
                                'are recorded (nothing was changed); the operational rollback is a restore';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {CONFIRM}, {RESOLVE}")
    op.execute(RECORD_BEFORE)
    op.execute(f"DROP VIEW {VIEW}")
    op.execute(_M76.QUEUE_SQL)
    op.execute(f"REVOKE ALL ON {VIEW} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON {VIEW} TO hyperchat_app, hyperchat_readonly")  # 0076 and 0089
    op.execute("ALTER TABLE public.payment_refund_confirmations DROP COLUMN grant_id")
    op.execute(_M76.CONFIRM_SQL)
    _only_the_app(_M76.CONFIRM)
    _action_check(OLD_ACTIONS, valid=False)  # challenges already issued for the actions stay as history
