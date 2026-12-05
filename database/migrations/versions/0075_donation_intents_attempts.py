"""W1: one donation intent with tracked payment attempts (Stripe and shared-ledger register, approved 2026-12-05).

Revision ID: 0075   (reserved for W1 by the coordinator 2026-12-05; final number confirmed at PR time)
Revises: 0074

Register IDs: P-1 (amended), OD-A3 (a), OD-S01-1, OD-S01-2, OD-S01-3 (a), OD-R1 (a), P-2 (storage only). Stripe stays
disabled: nothing here provisions a key or a secret. Each attempt IS a donations row, created by the existing runtime
checkout INSERT, so 0053 / 0056 / 0059 bind every attempt unchanged (GP v1.2 Phase 0, 02 option A).

* donation_intents (new): the donation a donor means to make, and its routing record (OD-S01-3 a): the country the
  server resolved and its source, and a peppered HMAC of the client IP (never the IP). hyperchat_app INSERT + SELECT,
  readonly SELECT; nobody updates or deletes, except donation_intents_purge_ip, the maintenance definer that clears
  ip_hash after 90 days (EXECUTE app and worker, as jobs_purge). country_source is a pattern, not an enum, so W2's
  Cloudflare reader needs no migration.
* donations gains intent_id (FK), attempt_finality (jsonb: the evidence that the attempt can no longer be paid) and
  card_country (P-2's risk signal: recorded only, read by nothing that decides a payment, a hold or a payout).
* Two partial unique indexes (P-1, database-enforced): at most one SUCCESS per intent, and at most one OPEN attempt per
  intent (not success and attempt_finality NULL). A Razorpay attempt is never made final here (no Razorpay evidence
  exists that an order can be closed: V-RZP), so Razorpay to Stripe switching is impossible by construction.
* donations_intent_guard (BEFORE INSERT OR UPDATE on donations):
  - INSERT, any role: an attempt names an intent of its own creator with the same status-token hash; a Stripe attempt
    needs an intent whose country is known and not IN (OD-R1 a: the database refuses Stripe for an India-routed or
    unrouted donation); under the intent's advisory lock, every earlier attempt must be final without money (no
    success, no open one): SQLSTATE HC075. Runtime roles: a Stripe row must name an intent; attempt_finality and
    card_country start NULL.
  - UPDATE, runtime roles: intent_id, payment_provider, streamer_id (of an attempt) and attempt_finality are frozen;
    card_country is set once, on a Stripe attempt only.
* payment_attempt_mark_final(p_order_id, p_provider) -> text (SECURITY DEFINER, EXECUTE hyperchat_app): the only
  writer of attempt_finality. P-1 amended: a signed failure event alone is insufficient. It requires BOTH
    (1) DB-verified: a signed checkout.session.expired for exactly this attempt (payment_webhook_events: provider
        stripe, that event type, this session id, this donation, outcome failed / already_failed), which only
        stripe_webhook_receive writes after verifying Stripe's signature in PostgreSQL; and
    (2) provider-attested by the API (read-only rk_ key, OD-S2): Stripe's own Checkout Session read back as status
        'expired' with payment_status 'unpaid', and its PaymentIntent absent or 'canceled'.
  (2) is supplied by the application and cannot be re-verified here; (1) cannot be forged by a stolen API credential.
  The evidence and a SHA-256 of the attested object are stored. Razorpay attempts are refused (not_closable).
  UNCONFIRMED until the sandbox (W3): that an expired session's PaymentIntent is canceled, and that the expire call
  and restricted-key scopes behave as documented.
* donation_intent_sibling_paid(p_donation) (owner, EXECUTE nobody): takes the intent's advisory lock and says whether
  another attempt of the intent is already paid.
* razorpay_webhook_receive (0066's body) and stripe_webhook_receive (0071's body), CREATE OR REPLACE with one branch
  each: a capture of an attempt whose sibling is already paid is outcome duplicate_intent_capture, credits nothing and
  writes the one captured_without_donation refund alert (OD-A3 a: an operator-confirmed refund; for Stripe the partner
  executes it, P-5; no refund API call anywhere). Lock order: L-1, the donation row, then the intent key.
* payment_refund_confirmations (new, append-only: payment_evidence_guard, 0029): an operator's confirmation that a
  queued refund was made (Razorpay: refunded in the dashboard, rfnd_ id) or asked of the partner (Stripe, P-5: the
  partner's reference or a re_ id). Who (actor_user_id), when, why, the provider, the payment id (pay_ / pi_) and the
  reference. One per refund alert. Written only by payment_refund_confirm; readonly SELECT; nobody updates or deletes.
* payment_refund_confirm(p_payment_id, p_reason, p_reference, p_actor) (SECURITY DEFINER, EXECUTE hyperchat_app, called
  only from the admin route, admin session + CSRF): the actor must be an active admin; under the payment's advisory
  lock the payment must have a refund-queue row in state 'queued'; the reference must fit its provider.
* payment_refund_queue (view, readonly SELECT): one row per refund alert; state queued / operator_confirmed (a
  payment_refund_confirmations row without signed evidence, OD-S01-2; with who confirmed and the reference) /
  resolved (an older resolution through the captured-without-donation route, 0053: its reason, actor and refund id;
  payment_refund_confirm refuses it as not_queued) / refunded / refund_partial (signed, non-conflicting processed
  refund evidence for that payment id, against the captured amount); evidence_overdue 7 days after a confirmation or
  a 'refunded' resolution without that evidence. system_alert_record and the resolve route are untouched (they take
  pay_ ids only).
* payment_webhook_events_outcome_check gains duplicate_intent_capture.

Not changed: payment_recover_captured (the success index is its backstop: a recovery of a second attempt raises,
crediting nothing), payment_monitor_alert, system_alert_record kinds.

Downgrade refuses while any intent, attempt column value or duplicate_intent_capture event exists.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0075"
down_revision = "0074"
branch_labels = None
depends_on = None

RUNTIME = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
           "hyperchat_readonly", "hyperchat_payrecovery", "hyperchat_paymonitor", "hyperchat_alertdelivery",
           "hyperchat_rates", "hyperchat_ledger")
EVERYONE = ", ".join(RUNTIME) + ", PUBLIC"
GUARD = "public.donations_intent_guard()"
SIBLING = "public.donation_intent_sibling_paid(uuid)"
MARK_FINAL = "public.payment_attempt_mark_final(text, jsonb)"
PURGE = "public.donation_intents_purge_ip(boolean)"
CONFIRM = "public.payment_refund_confirm(text, text, text, uuid)"
RECEIVE_RZP = "public.razorpay_webhook_receive(bytea, text, text, timestamp with time zone, jsonb)"
RECEIVE_STRIPE = "public.stripe_webhook_receive(bytea, text, timestamp with time zone, jsonb)"
DUPLICATE = "duplicate_intent_capture"
INTENT_KEY = "pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:intent:' || {}::text, 0))"
IP_RETENTION_DAYS = 90  # OD-S01-3 (a)


def _sibling_module(name: str) -> types.ModuleType:
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_0075", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(text: str, old: str, new: str) -> str:
    assert text.count(old) == 1, old[:80]
    return text.replace(old, new, 1)


def _lit(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


_M66, _M71 = _sibling_module("0066"), _sibling_module("0071")
RZP_BEFORE, STRIPE_BEFORE = _M66.RECEIVE_NEW, _M71.RECEIVE_NEW
OUTCOMES_BEFORE = _M71.OUTCOMES
OUTCOMES = OUTCOMES_BEFORE + (DUPLICATE,)

# ── the receive definers: a capture of an attempt whose sibling is paid credits nothing (both bodies share the line) ──
_PAID_BRANCH = ("                    ELSE\n"
                "                        -- OD-8: the API's moderation hint; the ban hold (NV5-7) is enforced here "
                "whatever it says")
_SIBLING_BRANCH = ("                    ELSIF public.donation_intent_sibling_paid(r.id) THEN\n"
                   "                        -- 0075 (P-1): another attempt of this donation intent is already paid: "
                   "nothing is\n"
                   "                        -- credited; the refund alert below queues it for an operator (OD-A3)\n"
                   f"                        v_result := '{DUPLICATE}';\n" + _PAID_BRANCH)
_RZP_CAPTURE = "OR (r.payment_status = 'success' AND r.provider_payment_id IS DISTINCT FROM v_payment));"
RZP_NEW = _once(RZP_BEFORE, _PAID_BRANCH, _SIBLING_BRANCH)
RZP_NEW = _once(RZP_NEW, _RZP_CAPTURE, _RZP_CAPTURE[:-2] + f"\n                        OR v_result = '{DUPLICATE}');")
_STRIPE_CAPTURE = "v_capture := v_completion AND v_check IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch');"
STRIPE_NEW = _once(STRIPE_BEFORE, _PAID_BRANCH, _SIBLING_BRANCH)
STRIPE_NEW = _once(STRIPE_NEW, _STRIPE_CAPTURE,
                   "v_capture := v_completion AND (v_check IN ('amount_mismatch', 'currency_mismatch', "
                   f"'payment_mismatch') OR v_result = '{DUPLICATE}');")

INTENTS_SQL = """
    CREATE TABLE public.donation_intents (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        streamer_id uuid NOT NULL REFERENCES public.streamers(id) ON DELETE RESTRICT,
        status_token_hash text NOT NULL CHECK (status_token_hash ~ '^[0-9a-f]{64}$'),
        country text CHECK (country ~ '^[A-Z]{2}$'),  -- NULL: unknown (Razorpay only)
        country_source text NOT NULL CHECK (country_source ~ '^[a-z][a-z0-9_:-]{0,31}$'),
        ip_hash text CHECK (ip_hash ~ '^[0-9a-f]{64}$'),  -- HMAC-SHA256(pepper, client IP); cleared after 90 days
        created_at timestamptz NOT NULL DEFAULT now()
    )
"""

COLUMNS_SQL = """
    ALTER TABLE public.donations
        ADD COLUMN intent_id uuid REFERENCES public.donation_intents(id) ON DELETE RESTRICT,
        ADD COLUMN attempt_finality jsonb CHECK (attempt_finality IS NULL OR jsonb_typeof(attempt_finality) = 'object'),
        ADD COLUMN card_country text CHECK (card_country ~ '^[A-Z]{2}$')
"""

_RUNTIME_LIST = ", ".join(f"'{r}'" for r in RUNTIME)
GUARD_SQL = f"""
    CREATE FUNCTION public.donations_intent_guard() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_runtime boolean := current_user::text IN ({_RUNTIME_LIST});
        i record;
    BEGIN
        IF TG_OP = 'INSERT' THEN
            IF v_runtime AND (NEW.attempt_finality IS NOT NULL OR NEW.card_country IS NOT NULL) THEN
                RAISE EXCEPTION 'a new attempt is neither final nor risk-signalled' USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NEW.intent_id IS NULL THEN
                IF v_runtime AND NEW.payment_provider = 'stripe' THEN
                    RAISE EXCEPTION 'a Stripe attempt belongs to a donation intent' USING ERRCODE = 'insufficient_privilege';
                END IF;
                RETURN NEW;
            END IF;
            SELECT di.streamer_id, di.status_token_hash, di.country INTO i
            FROM public.donation_intents di WHERE di.id = NEW.intent_id;
            IF NOT FOUND OR i.streamer_id IS DISTINCT FROM NEW.streamer_id
               OR i.status_token_hash IS DISTINCT FROM NEW.status_token_hash THEN
                RAISE EXCEPTION 'an attempt belongs to an intent of its own creator and carries its status token'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            -- OD-R1 (a): never Stripe for a donation routed to India or to no known country
            IF NEW.payment_provider = 'stripe' AND (i.country IS NULL OR i.country = 'IN') THEN
                RAISE EXCEPTION 'Stripe is never used for a donation routed to India or an unknown country'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
            -- P-1: a new attempt only once every earlier one is provably final without money (the open-attempt index
            -- is the backstop; the lock orders this check with the receive definers' sibling check)
            PERFORM {INTENT_KEY.format('NEW.intent_id')};
            IF EXISTS (SELECT 1 FROM public.donations x WHERE x.intent_id = NEW.intent_id
                       AND (x.payment_status = 'success' OR x.attempt_finality IS NULL)) THEN
                RAISE EXCEPTION 'an earlier attempt of this donation is paid or may still be paid' USING ERRCODE = 'HC075';
            END IF;
        ELSIF v_runtime THEN
            IF NEW.intent_id IS DISTINCT FROM OLD.intent_id OR NEW.attempt_finality IS DISTINCT FROM OLD.attempt_finality
               OR NEW.payment_provider IS DISTINCT FROM OLD.payment_provider
               OR (OLD.intent_id IS NOT NULL AND NEW.streamer_id IS DISTINCT FROM OLD.streamer_id) THEN
                RAISE EXCEPTION 'an attempt''s intent, provider and finality are fixed' USING ERRCODE = 'insufficient_privilege';
            END IF;
            IF NEW.card_country IS DISTINCT FROM OLD.card_country
               AND (OLD.card_country IS NOT NULL OR NEW.payment_provider IS DISTINCT FROM 'stripe') THEN
                RAISE EXCEPTION 'the card country is recorded once, on a Stripe attempt' USING ERRCODE = 'insufficient_privilege';
            END IF;
        END IF;
        RETURN NEW;
    END $$
"""

SIBLING_SQL = f"""
    CREATE FUNCTION public.donation_intent_sibling_paid(p_donation uuid) RETURNS boolean LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_intent uuid;
    BEGIN
        SELECT d.intent_id INTO v_intent FROM public.donations d WHERE d.id = p_donation;
        IF v_intent IS NULL THEN
            RETURN false;
        END IF;
        PERFORM {INTENT_KEY.format('v_intent')};
        RETURN EXISTS (SELECT 1 FROM public.donations x WHERE x.intent_id = v_intent AND x.id <> p_donation
                       AND x.payment_status = 'success');
    END $$
"""

MARK_FINAL_SQL = """
    CREATE FUNCTION public.payment_attempt_mark_final(p_order_id text, p_provider jsonb) RETURNS text
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE d record; v_event uuid; v_pi text;
    BEGIN
        SELECT dn.id, dn.intent_id, dn.payment_provider, dn.payment_status, dn.provider_order_id, dn.attempt_finality
            INTO d FROM public.donations dn WHERE dn.order_id = p_order_id FOR UPDATE OF dn;
        IF NOT FOUND OR d.intent_id IS NULL THEN
            RETURN 'not_found';
        ELSIF d.attempt_finality IS NOT NULL THEN
            RETURN 'already_final';
        ELSIF d.payment_provider IS DISTINCT FROM 'stripe' THEN
            RETURN 'not_closable';  -- a Razorpay order cannot be proven closed (V-RZP)
        ELSIF d.payment_status IS DISTINCT FROM 'failed' THEN
            RETURN 'not_failed';
        END IF;
        -- (1) DB-verified: the signed expiry of exactly this session and donation
        SELECT e.id INTO v_event FROM public.payment_webhook_events e
        WHERE e.provider = 'stripe' AND e.event_type = 'checkout.session.expired'
          AND e.provider_order_id = d.provider_order_id AND e.donation_id = d.id
          AND e.outcome IN ('failed', 'already_failed')
        ORDER BY e.received_at, e.id LIMIT 1;
        IF v_event IS NULL THEN
            RETURN 'no_signed_expiry';
        END IF;
        -- (2) provider-attested by the API: Stripe's own session read back expired and unpaid, its PaymentIntent
        -- absent or canceled (a canceled PaymentIntent can no longer be confirmed)
        v_pi := CASE WHEN pg_catalog.jsonb_typeof(p_provider -> 'payment_intent') = 'string'
                     THEN p_provider ->> 'payment_intent' END;
        IF p_provider IS NULL OR pg_catalog.jsonb_typeof(p_provider) <> 'object'
           OR p_provider ->> 'session_id' IS DISTINCT FROM d.provider_order_id
           OR p_provider ->> 'session_status' IS DISTINCT FROM 'expired'
           OR p_provider ->> 'payment_status' IS DISTINCT FROM 'unpaid'
           OR pg_catalog.jsonb_typeof(p_provider -> 'payment_intent') NOT IN ('string', 'null')
           OR (v_pi IS NOT NULL AND (v_pi !~ '^pi_[A-Za-z0-9_]{1,250}$'
                                     OR p_provider ->> 'payment_intent_status' IS DISTINCT FROM 'canceled')) THEN
            RETURN 'provider_not_final';
        END IF;
        UPDATE public.donations SET attempt_finality = pg_catalog.jsonb_build_object(
                'basis', 'stripe_expired_unpaid', 'signed_event_id', v_event::text,
                'session_status', 'expired', 'session_payment', 'unpaid', 'payment_intent', v_pi,
                'payment_intent_status', CASE WHEN v_pi IS NOT NULL THEN 'canceled' END,
                'attested_sha256', pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(p_provider::text, 'UTF8')),
                                                     'hex'),
                'verified_at', pg_catalog.now())
        WHERE id = d.id;
        RETURN 'final';
    END $$
"""

PURGE_SQL = f"""
    CREATE FUNCTION public.donation_intents_purge_ip(p_dry_run boolean) RETURNS bigint
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_n bigint;
    BEGIN
        -- OD-S01-3 (a): the routing IP hash is kept {IP_RETENTION_DAYS} days; the country and its source stay
        IF p_dry_run THEN
            SELECT count(*) INTO v_n FROM public.donation_intents
            WHERE ip_hash IS NOT NULL AND created_at < pg_catalog.now() - interval '{IP_RETENTION_DAYS} days';
        ELSE
            UPDATE public.donation_intents SET ip_hash = NULL
            WHERE ip_hash IS NOT NULL AND created_at < pg_catalog.now() - interval '{IP_RETENTION_DAYS} days';
            GET DIAGNOSTICS v_n = ROW_COUNT;
        END IF;
        RETURN v_n;
    END $$
"""

PAY_ID = {"razorpay": "^pay_[A-Za-z0-9]{1,40}$", "stripe": "^pi_[A-Za-z0-9_]{1,250}$"}
# Razorpay: the refund id; Stripe (P-5, the partner refunds): a re_ refund id or the partner's own reference
REFUND_REF = {"razorpay": "^rfnd_[A-Za-z0-9]{1,40}$", "stripe": "^[A-Za-z0-9][A-Za-z0-9_./:#-]{2,119}$"}

CONFIRMATIONS_SQL = f"""
    CREATE TABLE public.payment_refund_confirmations (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        alert_id uuid NOT NULL UNIQUE REFERENCES public.system_alerts(id) ON DELETE RESTRICT,
        provider text NOT NULL CHECK (provider IN ('razorpay', 'stripe')),
        payment_id text NOT NULL,
        refund_reference text NOT NULL,
        reason text NOT NULL CHECK (reason = btrim(reason) AND char_length(reason) BETWEEN 1 AND 500),
        actor_user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        created_at timestamptz NOT NULL DEFAULT now(),
        CONSTRAINT payment_refund_confirmations_ids CHECK (
            (provider = 'razorpay' AND payment_id ~ '{PAY_ID["razorpay"]}' AND refund_reference ~ '{REFUND_REF["razorpay"]}')
            OR (provider = 'stripe' AND payment_id ~ '{PAY_ID["stripe"]}' AND refund_reference ~ '{REFUND_REF["stripe"]}'))
    )
"""

CONFIRM_SQL = f"""
    CREATE FUNCTION public.payment_refund_confirm(p_payment_id text, p_reason text, p_reference text, p_actor uuid)
    RETURNS TABLE (o_result text, o_confirmation_id uuid, o_created_at timestamptz)
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE q record; v_reason text := btrim(p_reason); v_id uuid; v_at timestamptz; v_ids_fit boolean;
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor AND role = 'admin' AND is_active) THEN
            RETURN QUERY SELECT 'not_authorized'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        IF nullif(v_reason, '') IS NULL OR char_length(v_reason) > 500 OR p_payment_id IS NULL
           OR NOT (p_payment_id ~ '{PAY_ID["razorpay"]}' OR p_payment_id ~ '{PAY_ID["stripe"]}') THEN
            RETURN QUERY SELECT 'bad_request'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:refund:' || p_payment_id, 0));
        SELECT alert_id, provider, state INTO q FROM public.payment_refund_queue
        WHERE payment_id = p_payment_id ORDER BY alerted_at, alert_id LIMIT 1;
        IF NOT FOUND THEN
            RETURN QUERY SELECT 'not_found'::text, NULL::uuid, NULL::timestamptz; RETURN;
        ELSIF q.state <> 'queued' THEN  -- already confirmed, or signed refund evidence already exists
            RETURN QUERY SELECT 'not_queued'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        v_ids_fit := coalesce((q.provider = 'razorpay' AND p_payment_id ~ '{PAY_ID["razorpay"]}'
                               AND p_reference ~ '{REFUND_REF["razorpay"]}')
                              OR (q.provider = 'stripe' AND p_payment_id ~ '{PAY_ID["stripe"]}'
                                  AND p_reference ~ '{REFUND_REF["stripe"]}'), false);
        IF NOT v_ids_fit THEN
            RETURN QUERY SELECT 'bad_reference'::text, NULL::uuid, NULL::timestamptz; RETURN;
        END IF;
        INSERT INTO public.payment_refund_confirmations (alert_id, provider, payment_id, refund_reference, reason,
                                                         actor_user_id)
        VALUES (q.alert_id, q.provider, p_payment_id, p_reference, v_reason, p_actor)
        RETURNING id, created_at INTO v_id, v_at;
        RETURN QUERY SELECT 'confirmed'::text, v_id, v_at;
    END $$
"""

QUEUE_SQL = """
    CREATE VIEW public.payment_refund_queue AS
    SELECT a.id AS alert_id, a.created_at AS alerted_at, coalesce(a.context ->> 'provider', 'razorpay') AS provider,
           a.context ->> 'payment_id' AS payment_id, a.context ->> 'order_id' AS order_id,
           (a.context ->> 'donation_id') AS donation_id,
           (a.context ->> 'amount_paise')::bigint AS captured_paise, a.context ->> 'currency' AS currency,
           rc.created_at AS operator_confirmed_at, rc.actor_user_id AS operator_confirmed_by,
           rc.refund_reference, rc.reason AS operator_reason,
           res.created_at AS resolved_at, res.context ->> 'reason' AS resolved_reason,
           res.context ->> 'actor_user_id' AS resolved_by, res.context ->> 'refund_id' AS resolved_refund_id,
           coalesce(ev.refunded_paise, 0) AS refunded_paise,
           CASE WHEN ev.refunded_paise > 0 AND ev.refunded_paise >= (a.context ->> 'amount_paise')::bigint THEN 'refunded'
                WHEN ev.refunded_paise > 0 THEN 'refund_partial'
                WHEN rc.id IS NOT NULL THEN 'operator_confirmed'
                WHEN res.id IS NOT NULL THEN 'resolved'
                ELSE 'queued' END AS state,
           (coalesce(rc.created_at, CASE WHEN res.context ->> 'reason' = 'refunded' THEN res.created_at END)
                < pg_catalog.now() - interval '7 days'
            AND NOT coalesce(ev.refunded_paise >= (a.context ->> 'amount_paise')::bigint, false)) IS TRUE
           AS evidence_overdue
    FROM public.system_alerts a
    LEFT JOIN public.payment_refund_confirmations rc ON rc.alert_id = a.id
    LEFT JOIN LATERAL (
        -- the older captured-without-donation resolve route (0053; pay_ only): its append-only resolution row
        SELECT r.id, r.created_at, r.context FROM public.system_alerts r
        WHERE r.context ->> 'kind' = 'captured_without_donation_resolved'
          AND r.context ->> 'payment_id' = a.context ->> 'payment_id'
        ORDER BY r.created_at, r.id LIMIT 1) res ON true
    LEFT JOIN LATERAL (
        -- OD-S01-2: only signed refund evidence counts as refunded (processed, the ranked current row, not conflicting)
        SELECT sum(c.amount_paise) AS refunded_paise FROM public.payment_integrity_current c
        WHERE c.kind = 'refund' AND c.status = 'processed' AND NOT c.conflicting
          AND c.provider_payment_id = a.context ->> 'payment_id') ev ON true
    WHERE a.context ->> 'kind' = 'captured_without_donation'
"""


def _outcome_check(values) -> None:
    op.execute("ALTER TABLE public.payment_webhook_events DROP CONSTRAINT payment_webhook_events_outcome_check, "
               f"ADD CONSTRAINT payment_webhook_events_outcome_check CHECK (outcome IN {_lit(values)})")


def upgrade() -> None:
    op.execute(INTENTS_SQL)
    op.execute("CREATE INDEX donation_intents_streamer_idx ON public.donation_intents (streamer_id)")
    op.execute(COLUMNS_SQL)
    op.execute("CREATE INDEX donations_intent_idx ON public.donations (intent_id) WHERE intent_id IS NOT NULL")
    op.execute("CREATE UNIQUE INDEX donations_one_success_per_intent ON public.donations (intent_id) "
               "WHERE intent_id IS NOT NULL AND payment_status = 'success'")
    op.execute("CREATE UNIQUE INDEX donations_one_open_attempt_per_intent ON public.donations (intent_id) "
               "WHERE intent_id IS NOT NULL AND payment_status <> 'success' AND attempt_finality IS NULL")
    op.execute(GUARD_SQL)
    op.execute("CREATE TRIGGER donations_intent_guard BEFORE INSERT OR UPDATE ON public.donations "
               "FOR EACH ROW EXECUTE FUNCTION public.donations_intent_guard()")
    op.execute(SIBLING_SQL)
    op.execute(MARK_FINAL_SQL)
    op.execute(PURGE_SQL)
    _outcome_check(OUTCOMES)
    op.execute(RZP_NEW)  # CREATE OR REPLACE: owner, search path and ACL stay as they are
    op.execute(STRIPE_NEW)
    op.execute(CONFIRMATIONS_SQL)
    for trigger, when in (("guard", "BEFORE UPDATE OR DELETE"), ("guard_truncate", "BEFORE TRUNCATE")):
        op.execute(f"CREATE TRIGGER payment_refund_confirmations_{trigger} {when} ON public.payment_refund_confirmations "
                   f"FOR EACH {'STATEMENT' if trigger.endswith('truncate') else 'ROW'} "
                   "EXECUTE FUNCTION public.payment_evidence_guard()")  # 0029's evidence guard, unchanged
    op.execute(QUEUE_SQL)
    op.execute(CONFIRM_SQL)

    # ── privileges: 0007's default privileges gave app and worker DML and readonly SELECT on new tables ──
    op.execute("REVOKE ALL ON public.donation_intents, public.payment_refund_queue, public.payment_refund_confirmations "
               f"FROM {EVERYONE}")
    op.execute("GRANT SELECT, INSERT ON public.donation_intents TO hyperchat_app")
    op.execute("GRANT SELECT ON public.donation_intents, public.payment_refund_queue, public.payment_refund_confirmations "
               "TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {GUARD}, {SIBLING}, {MARK_FINAL}, {PURGE}, {CONFIRM} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {MARK_FINAL}, {CONFIRM} TO hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {PURGE} TO hyperchat_app, hyperchat_worker")
    op.execute(f"""
        DO $$
        DECLARE r text; p text;
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE oid IN ('public.donation_intents'::regclass,
                           'public.payment_refund_queue'::regclass, 'public.payment_refund_confirmations'::regclass)
                       AND relowner <> 'hyperchat_owner'::regrole)
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE oid IN ('{GUARD}'::regprocedure, '{SIBLING}'::regprocedure,
                              '{MARK_FINAL}'::regprocedure, '{PURGE}'::regprocedure, '{CONFIRM}'::regprocedure,
                              '{RECEIVE_RZP}'::regprocedure,
                              '{RECEIVE_STRIPE}'::regprocedure)
                          AND (proowner <> 'hyperchat_owner'::regrole
                               OR NOT proconfig @> ARRAY['search_path=pg_catalog, pg_temp'])) THEN
                RAISE EXCEPTION '0075 stopped: a new or changed object has the wrong owner or search path';
            END IF;
            FOREACH r IN ARRAY ARRAY[{_RUNTIME_LIST}, 'public'] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES',
                                         'TRIGGER'] LOOP
                    IF has_table_privilege(r, 'public.donation_intents', p)
                       <> ((r = 'hyperchat_app' AND p IN ('SELECT', 'INSERT')) OR (r = 'hyperchat_readonly' AND p = 'SELECT'))
                       OR has_table_privilege(r, 'public.payment_refund_queue', p)
                       <> (r = 'hyperchat_readonly' AND p = 'SELECT')
                       OR has_table_privilege(r, 'public.payment_refund_confirmations', p)
                       <> (r = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        RAISE EXCEPTION '0075 stopped: % has % beyond the design', r, p;
                    END IF;
                END LOOP;
                IF has_function_privilege(r, '{GUARD}', 'EXECUTE') OR has_function_privilege(r, '{SIBLING}', 'EXECUTE')
                   OR has_function_privilege(r, '{MARK_FINAL}', 'EXECUTE') <> (r = 'hyperchat_app')
                   OR has_function_privilege(r, '{CONFIRM}', 'EXECUTE') <> (r = 'hyperchat_app')
                   OR has_function_privilege(r, '{PURGE}', 'EXECUTE') <> (r IN ('hyperchat_app', 'hyperchat_worker'))
                   OR has_function_privilege(r, '{RECEIVE_RZP}', 'EXECUTE') <> (r = 'hyperchat_app')
                   OR has_function_privilege(r, '{RECEIVE_STRIPE}', 'EXECUTE') <> (r = 'hyperchat_app') THEN
                    RAISE EXCEPTION '0075 stopped: % holds a function right beyond the design', r;
                END IF;
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE intents bigint; attempts bigint; outcomes bigint; confirmations bigint;
        BEGIN
            SELECT count(*) INTO intents FROM public.donation_intents;
            SELECT count(*) INTO attempts FROM public.donations
            WHERE intent_id IS NOT NULL OR attempt_finality IS NOT NULL OR card_country IS NOT NULL;
            SELECT count(*) INTO outcomes FROM public.payment_webhook_events WHERE outcome = '{DUPLICATE}';
            SELECT count(*) INTO confirmations FROM public.payment_refund_confirmations;
            IF intents > 0 OR attempts > 0 OR outcomes > 0 OR confirmations > 0 THEN
                RAISE EXCEPTION 'downgrade of 0075 stopped: % intent(s), % attempt row(s), % {DUPLICATE} event(s), '
                                '% refund confirmation(s) would be lost (nothing was changed)', intents, attempts,
                                outcomes, confirmations;
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {CONFIRM}")
    op.execute("DROP VIEW public.payment_refund_queue")
    op.execute("DROP TABLE public.payment_refund_confirmations")  # empty (checked above): its triggers go with it
    op.execute(STRIPE_BEFORE)
    op.execute(RZP_BEFORE)
    _outcome_check(OUTCOMES_BEFORE)
    op.execute(f"DROP FUNCTION {PURGE}")
    op.execute(f"DROP FUNCTION {MARK_FINAL}")
    op.execute(f"DROP FUNCTION {SIBLING}")
    op.execute("DROP TRIGGER donations_intent_guard ON public.donations")
    op.execute(f"DROP FUNCTION {GUARD}")
    op.execute("ALTER TABLE public.donations DROP COLUMN card_country, DROP COLUMN attempt_finality, "
               "DROP COLUMN intent_id")  # its indexes go with the column
    op.execute("DROP TABLE public.donation_intents")
