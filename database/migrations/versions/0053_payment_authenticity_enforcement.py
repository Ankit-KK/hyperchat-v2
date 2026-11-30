"""Payment authenticity, stage P4 (owner 2026-11-29, SEC-02, SEC-04, SEC-07 and SEC-08 item 3): enforcement. From
this head on a donation is paid only through a signed Razorpay webhook verified inside PostgreSQL, or through the
single-operator recovery; no runtime credential can forge either.

Revision ID: 0053
Revises: 0052

Design of record: 0052-FINAL-REGISTER.md (wins) and 0052-DESIGN-rev2.md §3, §5, §8; the verifier entry is P0 §4.2.
Built on 0052's razorpay_webhook_signer, razorpay_integrity_parse, payment_webhook_secrets and the evidence columns.

SEC-02, the one completion path:
* razorpay_webhook_receive(p_raw, p_signature, p_header_event_id, p_received_at, p_moderation) -> jsonb: SECURITY
  DEFINER, search_path pg_catalog, pg_temp, EXECUTE hyperchat_app only. In one call it verifies the signature (0052's
  signer: no secret = 'no_secret', which the route answers 503, never 401; no signing account = 'bad_signature',
  nothing written), parses the exact raw bytes, deduplicates (the header event id, and the new UNIQUE (signed_account,
  body_sha256)), classifies the event from SIGNED fields only, takes lock order L-1 (the accounting state, then the
  donation FOR UPDATE) and writes the event row with body_sha256 and signed_account. It is the only path that sets a
  donation to success for the API: payment.captured whose signed status, currency and subunit amount match the locked
  donation, and whose payment id completes no other donation. payment.failed moves pending -> failed. Refund and
  dispute evidence is derived with 0052's parser and written here (the app may no longer INSERT it).
  p_moderation is the API's hint {auto, vaani, app_check}: moderation stays a runtime power by design (OD-8), but the
  SQL forces the ban hold (NV5-7), and app_check (the API's fetch_payment cross-check: amount_mismatch,
  currency_mismatch, payment_mismatch, payment_not_found) can only refuse a capture, never grant one.
  The API still runs, in the SAME transaction, what the definer cannot: the realtime outbox and jobs follow-ups of a
  completion and PAY-15's _settle_accounting (the Python evaluator; donation_accounting_apply re-derives the amount
  from stored evidence), and the captured-without-donation alert.
* The evidence INSERT revoke: hyperchat_app keeps SELECT only on payment_webhook_events and payment_integrity_events.
  A NOT VALID CHECK makes body_sha256 and signed_account mandatory on every row written from now on (earlier rows keep
  NULL; the tables are append-only, so no old row is ever re-checked).
* donations_authenticity_guard: BEFORE INSERT OR UPDATE OR DELETE, FOR EACH ROW, NOT a definer, keyed on current_user
  in the six runtime roles (verify.RUNTIME_ROLES). Inside the receive and recovery definers current_user is the owner,
  so only definer code passes; SET ROLE cannot reach the owner. It sorts before donations_credit_writer, so a forged
  write is refused before the credit writer runs. For a runtime role it refuses:
    INSERT  anything but payment_status 'pending' with no provider_payment_id; a NULL or malformed status_token_hash
            (SEC-07 mechanism (b), owner 2026-11-29)
    UPDATE  a change to 'success'; any change of provider_payment_id (NULL -> id included); any change of
            status_token_hash, to NULL included (SEC-07 requirement 4)
    DELETE  a donation whose payment_status is 'success' (SEC-08 item 3; 0031's pinned delete guard is unchanged)
  pending -> failed stays allowed (non-financial). The owner and migrator (the cutover ETL's "reset all") are
  unaffected.

SEC-04, recovery (single operator, owner 2026-11-29; no second label, no dual control claimed):
* hyperchat_payrecovery (deploy/postgres/roles.sql: LOGIN NOINHERIT, CONNECTION LIMIT 1, mapped only from root) gets
  USAGE on schema public and EXECUTE on payment_recover_captured only. This migration stops if the role is missing.
* payment_recover_captured(p_order_id, p_evidence, p_operator, p_reason, p_amount_ack) -> jsonb: SECURITY DEFINER.
  The CLI (python -m app.payments.recover) makes the three Razorpay lookups of §8.1 (GET /orders/{id},
  /orders/{id}/payments, /payments/{id}) and passes what they said plus the SHA-256 of each raw response. The function
  re-checks everything against the locked donation and refuses (an audited 'refused' row, nothing else written)
  unless: the donation is a V2 checkout, pending or failed, at least 15 minutes old; no signed completion and no
  integrity evidence exists for it; the order, its single captured payment and the payment agree with each other and
  with the donation (account, order, subunit amount, currency, status); the payment id completes no other donation;
  fewer than 10 recoveries happened in the last hour. Above the provisional Rs 5,000 (amount_inr), the reason must be
  at least 100 characters and p_amount_ack must equal "<amount> <currency>" as stored; the alert is then 'critical'.
  On success it writes the transition (moderation from the creator's switches plus the ban hold; the !vaani
  celebration is not applied on this path), the follow-ups the API writes for a webhook completion (realtime
  new-donation, plus goal-progress and leaderboard-updated when auto-approved; moderator_notify, plus donation_audio
  when auto-approved), one 'payment_recovered' system alert (the off-host Discord record) and the audit row. A second
  run gives 'already_paid'. Integrity evidence is refused, so nothing is left for accounting to settle.
* payment_recovery_events: the immutable audit (0029's payment_evidence_guard), SELECT for hyperchat_readonly only.

SEC-08 amount rules, finite values (Strix finding 4, owner-approved SEC-08; coordinator 2026-11-30): 0052's CHECKs
accept NaN (PostgreSQL sorts NaN above every number, and NaN = NaN), and plain-numeric amount also accepts +-Infinity.
donations_amount_finite, donations_amount_inr_finite and donations_exchange_rate_inr_finite require
-Infinity < value < Infinity, which refuses NaN and both infinities for every role. Existing rows are counted first, as
in 0052: one bad row stops the upgrade, changing nothing.

Coordinator conditions (2026-11-30):
* The guard keys on current_user (this supersedes SEC-07's "session_user" wording). Inside a definer current_user is
  the owner, so the guard trusts exactly the SECURITY DEFINER code that writes donations. The completion definers are
  the named list COMPLETION_DEFINERS (a future provider's path is one more entry). database/tests pins the inventory:
  every other donations-writing definer touches no status, payment id or status hash, and deletes nothing.
* app_check must be one of the four mismatch codes; any other value stops the call (invalid_parameter_value).
* A signed payment.captured that ends failed on a mismatch also sets captured_without_donation: money was captured.
* The captured-without-donation (refund) alert is written by the definer itself, as the owner, in the receive
  transaction (once per payment id, under app.alerts' advisory key), for an unknown or imported order and for a
  mismatched capture. No runtime path writes it any more (0054 drops it from the runtime alert writer), so a stolen
  credential cannot forge refund alerts.
* A recovery refused as evidence_present raises a payment_recovery_refused operator alert (a code: manual review),
  because the SEC-06 monitor will keep flagging that payment.

Downgrade refuses (changing nothing) while a recovery audit row exists (it would be lost), and while any donation was
completed through the receive definer unless the session sets hyperchat.downgrade_override = '0053' (recorded as a
downgrade_override security event). It is never part of a routine rollback: old code cannot complete a payment
anyway once its release is rolled back alone, so a code-only rollback fails closed.
"""

from alembic import op

revision = "0053"
down_revision = "0052"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, hyperchat_payrecovery, PUBLIC")
# verify.RUNTIME_ROLES (a unit test compares them)
RUNTIME_ROLES = ("hyperchat_app", "hyperchat_worker", "hyperchat_auth", "hyperchat_lifecycle", "hyperchat_stepup",
                 "hyperchat_readonly")
RECOVERY_ROLE = "hyperchat_payrecovery"
SP = "SET search_path = pg_catalog, pg_temp"
RECEIVE = "public.razorpay_webhook_receive(bytea, text, text, timestamp with time zone, jsonb)"
RECOVER = "public.payment_recover_captured(text, jsonb, text, text, text)"
GUARD = "public.donations_authenticity_guard()"
# integrity.DISPUTE_EVENTS | integrity.REFUND_EVENTS (a unit test compares them)
INTEGRITY_EVENTS = ("payment.dispute.created", "payment.dispute.under_review", "payment.dispute.action_required",
                    "payment.dispute.won", "payment.dispute.lost", "payment.dispute.closed", "refund.created",
                    "refund.processed", "refund.failed")
MISMATCHES = ("amount_mismatch", "currency_mismatch", "payment_mismatch", "payment_not_found")  # rules.MISMATCHES
AUDIO_DELAY_SECONDS = 10  # rules.AUDIO_DELAY_SECONDS
OUTBOX_MAX_ATTEMPTS = 6  # app.realtime.outbox.MAX_ATTEMPTS
JOB_ATTEMPTS = {"moderator_notify": 5, "donation_audio": 4}  # app.jobs.queue.KINDS
RECOVERY_MIN_AGE_MINUTES = 15  # OD-6
RECOVERY_RATE_PER_HOUR = 10  # OD-7 / SEC-05
ENHANCED_ABOVE_INR = 5000  # OD-7 (provisional): the single-operator enhanced review
ENHANCED_REASON_MIN = 100
DUPLICATE = "HC053"  # internal: a concurrent delivery recorded this event first
# The SECURITY DEFINER functions that may set a donation to success (the guard trusts current_user = owner; a test
# pins every donations-writing definer). One entry per completion path: a future provider is an added entry.
COMPLETION_DEFINERS = ("razorpay_webhook_receive", "payment_recover_captured")
FINITE = ("amount", "amount_inr", "exchange_rate_inr")  # SEC-08: NaN and +-Infinity refused (NaN sorts above Infinity)


def _finite(column: str) -> str:
    """-Infinity < x < Infinity: false for NaN (it sorts above Infinity) and both infinities; NULL passes (a CHECK)."""
    return f"{column} > '-Infinity'::numeric AND {column} < 'Infinity'::numeric"


def _lit(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _int(e: str) -> str:
    """The JSON (json, not jsonb) integer token at `e` as numeric, or NULL (5.0, 1e2 and strings are not integers)."""
    t = f"pg_catalog.btrim(({e})::text)"
    return (f"(CASE WHEN pg_catalog.json_typeof({e}) = 'number' AND {t} ~ '^-?(0|[1-9][0-9]{{0,17}})$' "
            f"THEN {t}::numeric END)")


def _str(e: str) -> str:
    return f"(CASE WHEN pg_catalog.json_typeof({e}) = 'string' THEN ({e}) #>> '{{}}' END)"


def _jint(e: str) -> str:
    """A jsonb non-negative integer at path `e` as bigint, or NULL."""
    return (f"(CASE WHEN pg_catalog.jsonb_typeof({e}) = 'number' AND ({e}) #>> '{{}}' ~ '^(0|[1-9][0-9]{{0,15}})$' "
            f"THEN (({e}) #>> '{{}}')::bigint END)")


def _jstr(e: str, pattern: str) -> str:
    return f"(CASE WHEN pg_catalog.jsonb_typeof({e}) = 'string' AND ({e}) #>> '{{}}' ~ '{pattern}' THEN ({e}) #>> '{{}}' END)"


def _jhex(e: str) -> str:
    return f"pg_catalog.decode({_jstr(e, '^[0-9a-f]{64}$')}, 'hex')"


# The donation a Razorpay order belongs to: order_lookup first, else the one donation carrying it (a legacy row outside
# order_lookup; ambiguous duplicates are never guessed), as PaymentRepository.by_provider_order. Sets v_id.
BY_ORDER = """
            v_id := NULL;
            SELECT o.donation_id INTO v_id FROM public.order_lookup o WHERE o.razorpay_order_id = {order};
            IF v_id IS NULL AND {order} IS NOT NULL THEN
                SELECT pg_catalog.count(*), (pg_catalog.array_agg(x.id))[1] INTO v_n, v_id
                FROM (SELECT dn.id FROM public.donations dn WHERE dn.provider_order_id = {order} LIMIT 2) x;
                IF v_n <> 1 THEN
                    v_id := NULL;
                END IF;
            END IF;"""
# The locked donation (lock order L-1: the caller took payment_accounting_lock_state() first). Sets r and v_found.
LOCK_DONATION = """
            SELECT dn.id, dn.streamer_id, dn.order_id, dn.provider_order_id, dn.amount, dn.amount_inr,
                       dn.currency::text AS currency, dn.payment_status, dn.provider_payment_id, dn.donor_name,
                       dn.created_at, dn.payment_account,
                       COALESCE(dn.payment_account, s.razorpay_account) AS account,
                       dn.legacy_source_table IS NOT NULL AS imported,
                       (dn.legacy_source_table IS NULL AND dn.payment_account IS NOT NULL
                        AND dn.provider_order_id IS NOT NULL) AS v2,
                       dn.voice_message_url IS NOT NULL AS has_voice,
                       (dn.hypersound_url IS NOT NULL OR dn.ai_kind IS NOT NULL) AS has_hypersound,
                       dn.media_url IS NOT NULL AS has_media,
                       s.text_approval_required, s.voice_approval_required, s.media_approval_required,
                       EXISTS (SELECT 1 FROM public.banned_donors b WHERE b.streamer_id = dn.streamer_id
                               AND b.is_active = true AND b.donor_name_lower = pg_catalog.lower(dn.donor_name)) AS banned
                INTO r FROM public.donations dn JOIN public.streamers s ON s.id = dn.streamer_id
                WHERE dn.id = v_id FOR UPDATE OF dn;
            v_found := FOUND;"""

GUARD_SQL = f"""
    CREATE FUNCTION public.donations_authenticity_guard() RETURNS trigger LANGUAGE plpgsql {SP} AS $$
    BEGIN
        -- current_user, not session_user: inside the receive and recovery definers it is the owner (design §3)
        IF current_user::text IN {_lit(RUNTIME_ROLES)} THEN
            IF TG_OP = 'INSERT' THEN
                IF NEW.payment_status IS DISTINCT FROM 'pending' OR NEW.provider_payment_id IS NOT NULL THEN
                    RAISE EXCEPTION 'payment status is written only by the payment verifier'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                IF NEW.status_token_hash IS NULL OR NEW.status_token_hash !~ '^[0-9a-f]{{64}}$' THEN
                    RAISE EXCEPTION 'a new donation carries its status token hash'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
            ELSIF TG_OP = 'UPDATE' THEN
                IF NEW.payment_status = 'success' AND OLD.payment_status IS DISTINCT FROM 'success' THEN
                    RAISE EXCEPTION 'payment status is written only by the payment verifier'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                IF NEW.provider_payment_id IS DISTINCT FROM OLD.provider_payment_id THEN
                    RAISE EXCEPTION 'the provider payment id is written only by the payment verifier'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                IF NEW.status_token_hash IS DISTINCT FROM OLD.status_token_hash THEN
                    RAISE EXCEPTION 'the status token hash is fixed at checkout'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
            ELSIF OLD.payment_status = 'success' THEN
                RAISE EXCEPTION 'a paid donation is never deleted by a runtime role'
                    USING ERRCODE = 'insufficient_privilege';
            END IF;
        END IF;
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END $$
"""

_E = "v_entity"
RECEIVE_SQL = f"""
    CREATE FUNCTION public.razorpay_webhook_receive(p_raw bytea, p_signature text, p_header_event_id text,
        p_received_at timestamptz, p_moderation jsonb) RETURNS jsonb
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SP} AS $$
    DECLARE
        v_signers text[]; v_hash bytea; v_event_id text; b json; v_type text; {_E} json; v_order text;
        v_payment text; v_id uuid; v_n bigint; r record; v_found boolean := false; v_account text; v_outcome text;
        v_result text; v_event uuid; v_event_donation uuid; v_auto boolean := false; v_vaani boolean := false;
        v_check text; v_p jsonb; v_match text := 'none'; v_ok boolean; v_status text; v_amount numeric;
        v_currency text; v_capture boolean := false; v_integrity boolean := false; v_paid_with text;
        v_alerted boolean := false;
    BEGIN
        IF p_raw IS NULL OR pg_catalog.octet_length(p_raw) > 65536 THEN  -- service.WEBHOOK_MAX_BYTES
            RETURN pg_catalog.jsonb_build_object('result', 'malformed');
        END IF;
        v_signers := public.razorpay_webhook_signer(p_raw, p_signature);
        IF v_signers IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'no_secret');  -- the route answers 503, never 401
        END IF;
        IF pg_catalog.cardinality(v_signers) = 0 THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_signature');
        END IF;
        BEGIN  -- strict UTF-8 JSON valid as jsonb too, as razorpay.webhook_json reads it
            b := pg_catalog.convert_from(p_raw, 'UTF8')::json;
            PERFORM b::jsonb;
        EXCEPTION WHEN data_exception OR program_limit_exceeded THEN
            RETURN pg_catalog.jsonb_build_object('result', 'malformed');
        END;
        IF pg_catalog.json_typeof(b) IS DISTINCT FROM 'object' THEN
            RETURN pg_catalog.jsonb_build_object('result', 'malformed');
        END IF;
        v_hash := pg_catalog.sha256(p_raw);
        v_event_id := CASE WHEN p_header_event_id ~ '^[A-Za-z0-9_-]{{1,64}}$' THEN p_header_event_id
                           ELSE 'sha256:' || pg_catalog.encode(v_hash, 'hex') END;  -- same body, same id
        IF EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.provider = 'razorpay'
                   AND e.event_id = v_event_id)
           OR EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.body_sha256 = v_hash
                      AND e.signed_account = ANY (v_signers)) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'duplicate');
        END IF;
        v_type := coalesce({_str("b -> 'event'")}, 'unknown');
        {_E} := b -> 'payload' -> 'payment' -> 'entity';
        IF pg_catalog.json_typeof({_E}) IS DISTINCT FROM 'object' THEN
            {_E} := NULL;
        END IF;
        v_order := {_str(f"{_E} -> 'order_id'")};
        IF NOT coalesce(v_order ~ '^order_[A-Za-z0-9]{{1,40}}$', false) THEN
            v_order := NULL;
        END IF;
        v_payment := {_str(f"{_E} -> 'id'")};
        IF NOT coalesce(v_payment ~ '^pay_[A-Za-z0-9]{{1,40}}$', false) THEN
            v_payment := NULL;
        END IF;
        v_account := v_signers[1];
        v_id := NULL;  -- r is read below on every path: assign it its (NULL) shape first
        {LOCK_DONATION}
        BEGIN  -- a subtransaction: a concurrent duplicate undoes everything below
            IF v_type IN {_lit(INTEGRITY_EVENTS)} THEN
                v_p := public.razorpay_integrity_parse(p_raw);
                IF v_p IS NULL THEN
                    v_outcome := 'no_order';
                ELSE
                    PERFORM public.payment_accounting_lock_state();  -- L-1: the state before the donation
                    SELECT dn.id INTO v_id FROM public.donations dn WHERE dn.provider_payment_id = v_p ->> 'payment_id';
                    IF v_id IS NOT NULL THEN
                        v_match := 'payment';
                    ELSIF v_p ->> 'order_id' IS NOT NULL THEN
                        {BY_ORDER.format(order="(v_p ->> 'order_id')")}
                        IF v_id IS NOT NULL THEN
                            v_match := 'order';
                        END IF;
                    END IF;
                    {LOCK_DONATION}
                    -- the label after the row lock: a capture that committed while this call waited makes it a
                    -- payment match (deterministic; before 0053 a K2 interleaving could store order + consistent)
                    IF v_found AND r.provider_payment_id IS NOT DISTINCT FROM (v_p ->> 'payment_id') THEN
                        v_match := 'payment';
                    END IF;
                    IF NOT v_found THEN
                        v_match := 'none';
                    END IF;
                    IF v_found AND NOT coalesce(r.account = ANY (v_signers), false) THEN  -- no account: never ours
                        v_outcome := 'account_mismatch';
                        v_event_donation := r.id;
                    ELSE
                        v_integrity := true;
                        v_account := CASE WHEN v_found THEN r.account ELSE v_signers[1] END;
                        v_event_donation := CASE WHEN v_found THEN r.id END;
                        -- integrity.consistent
                        v_ok := (v_p ->> 'complete')::boolean AND (NOT v_found OR (
                            r.payment_status = 'success' AND (v_p ->> 'currency') = r.currency
                            AND (v_p ->> 'amount_paise')::numeric <= r.amount * 100));
                        v_outcome := CASE WHEN NOT v_found THEN 'integrity_unknown_payment'
                                          WHEN v_ok THEN 'integrity_recorded' ELSE 'integrity_mismatch' END;
                    END IF;
                END IF;
                v_result := v_outcome;
            ELSIF v_type NOT IN ('payment.captured', 'payment.failed', 'payment.authorized') THEN
                v_outcome := 'ignored';
                v_result := v_outcome;
            ELSIF v_order IS NULL OR v_payment IS NULL THEN
                v_outcome := CASE WHEN v_type = 'payment.authorized' THEN 'ignored' ELSE 'no_order' END;
                v_result := v_outcome;
            ELSE
                PERFORM public.payment_accounting_lock_state();  -- L-1
                {BY_ORDER.format(order="v_order")}
                {LOCK_DONATION}
                IF NOT v_found OR r.imported THEN
                    -- NV3-1: an imported legacy order is history, never completed or failed here
                    v_outcome := 'unknown_order';
                    v_capture := v_type IN ('payment.captured', 'payment.authorized');
                    v_event_donation := CASE WHEN v_found THEN r.id END;
                ELSIF v_type = 'payment.authorized' THEN  -- captured follows
                    v_outcome := 'ignored';
                ELSIF NOT coalesce(r.account = ANY (v_signers), false) THEN  -- no account: never a signer
                    v_outcome := 'account_mismatch';
                    v_event_donation := r.id;
                ELSE
                    v_account := r.account;
                    v_event_donation := r.id;
                    IF v_type = 'payment.failed' THEN
                        v_check := 'failed';
                    ELSE
                        v_status := {_str(f"{_E} -> 'status'")};
                        v_currency := {_str(f"{_E} -> 'currency'")};
                        v_amount := {_int(f"{_E} -> 'amount'")};
                        IF p_moderation ->> 'app_check' IS NOT NULL
                           AND p_moderation ->> 'app_check' NOT IN {_lit(MISMATCHES)} THEN
                            RAISE EXCEPTION 'unknown cross-check code' USING ERRCODE = 'invalid_parameter_value';
                        END IF;
                        v_check := CASE
                            WHEN p_moderation ->> 'app_check' IN {_lit(MISMATCHES)} THEN p_moderation ->> 'app_check'
                            WHEN v_status IS DISTINCT FROM 'captured' THEN 'payment_mismatch'
                            WHEN v_currency IS DISTINCT FROM r.currency THEN 'currency_mismatch'
                            WHEN v_amount IS DISTINCT FROM r.amount * 100 THEN 'amount_mismatch'
                            WHEN EXISTS (SELECT 1 FROM public.donations x WHERE x.provider_payment_id = v_payment
                                         AND x.id <> r.id) THEN 'payment_mismatch'
                            ELSE 'captured' END;
                    END IF;
                    IF r.payment_status = 'success' THEN
                        v_result := 'already_paid';
                        v_paid_with := r.provider_payment_id;
                    ELSIF v_check <> 'captured' THEN
                        IF r.payment_status = 'failed' THEN
                            v_result := 'already_failed';
                        ELSE
                            UPDATE public.donations SET payment_status = 'failed', moderation_status = 'rejected'
                            WHERE id = r.id;
                            v_result := 'failed';
                        END IF;
                    ELSE
                        -- OD-8: the API's moderation hint; the ban hold (NV5-7) is enforced here whatever it says
                        v_vaani := NOT r.banned AND coalesce(p_moderation -> 'vaani' = 'true'::jsonb, false);
                        v_auto := NOT r.banned AND NOT v_vaani
                                  AND coalesce(p_moderation -> 'auto' = 'true'::jsonb, false);
                        UPDATE public.donations SET payment_status = 'success', provider_payment_id = v_payment,
                            moderation_status = CASE WHEN v_auto OR v_vaani THEN 'auto_approved' ELSE 'pending' END,
                            approved_at = CASE WHEN v_auto OR v_vaani THEN pg_catalog.now() END,
                            approved_by_label = CASE WHEN v_auto OR v_vaani THEN 'system' END,
                            approved_by_moderator_id = NULL,
                            audio_scheduled_at = CASE WHEN v_auto THEN pg_catalog.now()
                                + pg_catalog.make_interval(secs => {AUDIO_DELAY_SECONDS}) END
                        WHERE id = r.id;
                        v_result := 'completed';
                    END IF;
                    -- a mismatch is recorded as such, whatever it did to the donation
                    v_outcome := CASE WHEN v_check IN {_lit(MISMATCHES)} THEN v_check ELSE v_result END;
                    -- money was captured but nothing was credited for it: the refund alert (coordinator Q3)
                    v_capture := v_type = 'payment.captured' AND v_check IN {_lit(MISMATCHES)};
                END IF;
                v_result := coalesce(v_result, v_outcome);
            END IF;
            INSERT INTO public.payment_webhook_events (event_id, event_type, account, provider_order_id,
                provider_payment_id, donation_id, outcome, received_at, body_sha256, signed_account)
            VALUES (v_event_id, pg_catalog.left(v_type, 64), v_account, v_order, v_payment, v_event_donation,
                    v_outcome, coalesce(p_received_at, pg_catalog.now()), v_hash, v_account)
            ON CONFLICT DO NOTHING RETURNING id INTO v_event;
            IF v_event IS NULL THEN
                RAISE EXCEPTION 'duplicate webhook event' USING ERRCODE = '{DUPLICATE}';
            END IF;
            IF v_capture THEN
                -- the refund alert, as the owner in THIS transaction (P5 / coordinator: no runtime path writes it):
                -- once per payment id, under app.alerts' own advisory key, so a redelivery adds nothing
                PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
                    'hyperchat:captured-without-donation:' || v_payment, 0));
                IF NOT EXISTS (SELECT 1 FROM public.system_alerts a WHERE a.context->>'kind' = 'captured_without_donation'
                               AND a.context->>'payment_id' = v_payment) THEN
                    INSERT INTO public.system_alerts (source, severity, message, context)
                    VALUES ('payments', 'critical', 'refund_required', pg_catalog.jsonb_strip_nulls(
                        pg_catalog.jsonb_build_object('kind', 'captured_without_donation', 'payment_id', v_payment,
                            'order_id', v_order, 'account', v_account, 'event_type', pg_catalog.left(v_type, 64),
                            'amount_paise', CASE WHEN {_int(f"{_E} -> 'amount'")} >= 0
                                                 THEN {_int(f"{_E} -> 'amount'")} END,
                            'currency', CASE WHEN {_str(f"{_E} -> 'currency'")} ~ '^[A-Z]{{3}}$'
                                             THEN {_str(f"{_E} -> 'currency'")} END,
                            'donation_id', v_event_donation::text)));
                    v_alerted := true;
                END IF;
            END IF;
            IF v_integrity THEN
                INSERT INTO public.payment_integrity_events (webhook_event_id, donation_id, match_type, account, kind,
                    event_type, provider_ref, provider_payment_id, provider_order_id, phase, status, amount_paise,
                    currency, amount_deducted_paise, reason_code, respond_by, provider_event_at, consistent,
                    received_at, payment_amount_refunded_paise)
                VALUES (v_event, v_event_donation, v_match, v_account, v_p ->> 'kind', v_p ->> 'event_type',
                        v_p ->> 'provider_ref', v_p ->> 'payment_id', v_p ->> 'order_id', v_p ->> 'phase',
                        v_p ->> 'status', (v_p ->> 'amount_paise')::bigint, v_p ->> 'currency',
                        (v_p ->> 'amount_deducted_paise')::bigint, v_p ->> 'reason_code',
                        pg_catalog.to_timestamp((v_p ->> 'respond_by')::double precision),
                        pg_catalog.to_timestamp((v_p ->> 'provider_event_at')::double precision), v_ok,
                        coalesce(p_received_at, pg_catalog.now()), (v_p ->> 'payment_amount_refunded_paise')::bigint);
            END IF;
        EXCEPTION WHEN SQLSTATE '{DUPLICATE}' THEN
            RETURN pg_catalog.jsonb_build_object('result', 'duplicate');
        END;
        RETURN pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object(
            'result', v_result, 'outcome', v_outcome, 'event_type', pg_catalog.left(v_type, 64),
            'account', v_account, 'provider_order_id', v_order, 'provider_payment_id', v_payment,
            'donation_id', v_event_donation::text, 'streamer_id', CASE WHEN v_found THEN r.streamer_id::text END,
            'order_id', CASE WHEN v_found THEN r.order_id END, 'imported', CASE WHEN v_found THEN r.imported END,
            'auto', v_auto, 'vaani', v_vaani, 'paid_with', v_paid_with,
            'integrity', v_integrity, 'match_type', CASE WHEN v_integrity THEN v_match END,
            'evidence_status', CASE WHEN v_integrity THEN v_p ->> 'status' END,
            'captured_without_donation', v_capture, 'alerted', v_alerted,
            'amount_paise', CASE WHEN v_capture THEN {_int(f"{_E} -> 'amount'")} END,
            'currency', CASE WHEN v_capture AND {_str(f"{_E} -> 'currency'")} ~ '^[A-Z]{{3}}$'
                             THEN {_str(f"{_E} -> 'currency'")} END));
    END $$
"""

_EV = "p_evidence"
RECOVER_SQL = f"""
    CREATE FUNCTION public.payment_recover_captured(p_order_id text, p_evidence jsonb, p_operator text,
        p_reason text, p_amount_ack text) RETURNS jsonb
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER {SP} AS $$
    DECLARE
        v_id uuid; v_n bigint; r record; v_found boolean := false; v_refusal text; v_result text := 'refused';
        v_enhanced boolean := false; v_auto boolean := false;
        v_account text := {_jstr(f"{_EV} -> 'account'", '^[a-z]{1,32}$')};
        v_provider_order text := {_jstr(f"{_EV} #> '{{order,id}}'", '^order_[A-Za-z0-9]{1,40}$')};
        v_order_amount bigint := {_jint(f"{_EV} #> '{{order,amount}}'")};
        v_order_currency text := {_jstr(f"{_EV} #> '{{order,currency}}'", '^[A-Z]{3}$')};
        v_order_status text := {_jstr(f"{_EV} #> '{{order,status}}'", '^[a-z_]{1,32}$')};
        v_captured_count bigint := {_jint(f"{_EV} #> '{{payments,captured}}'")};
        v_payment text := {_jstr(f"{_EV} #> '{{payment,id}}'", '^pay_[A-Za-z0-9]{1,40}$')};
        v_payment_order text := {_jstr(f"{_EV} #> '{{payment,order_id}}'", '^order_[A-Za-z0-9]{1,40}$')};
        v_payment_status text := {_jstr(f"{_EV} #> '{{payment,status}}'", '^[a-z_]{1,32}$')};
        v_payment_captured boolean := ({_EV} #> '{{payment,captured}}') = 'true'::jsonb;
        v_payment_amount bigint := {_jint(f"{_EV} #> '{{payment,amount}}'")};
        v_payment_currency text := {_jstr(f"{_EV} #> '{{payment,currency}}'", '^[A-Z]{3}$')};
        v_sha_order bytea := {_jhex(f"{_EV} #> '{{sha256,order}}'")};
        v_sha_payments bytea := {_jhex(f"{_EV} #> '{{sha256,payments}}'")};
        v_sha_payment bytea := {_jhex(f"{_EV} #> '{{sha256,payment}}'")};
        v_fetched timestamptz;
    BEGIN
        IF p_operator IS NULL OR pg_catalog.char_length(pg_catalog.btrim(p_operator)) NOT BETWEEN 1 AND 128
           OR p_operator ~ '[[:cntrl:]]' OR p_reason IS NULL
           OR pg_catalog.char_length(pg_catalog.btrim(p_reason)) NOT BETWEEN 10 AND 2000 OR p_order_id IS NULL
           OR p_order_id !~ '^[A-Za-z0-9_-]{{1,100}}$' THEN
            RAISE EXCEPTION 'recovery needs an order id, an operator label and a reason of 10-2000 characters'
                USING ERRCODE = 'invalid_parameter_value';
        END IF;
        BEGIN
            v_fetched := ({_EV} ->> 'fetched_at')::timestamptz;
        EXCEPTION WHEN data_exception THEN
            v_fetched := NULL;
        END;
        -- one recovery at a time (the hourly count below is exact), then lock order L-1
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('hyperchat:payment-recovery', 0));
        PERFORM public.payment_accounting_lock_state();
        SELECT dn.id INTO v_id FROM public.donations dn WHERE dn.order_id = p_order_id;
        {LOCK_DONATION}
        IF v_found THEN
            v_enhanced := r.amount_inr > {ENHANCED_ABOVE_INR};
        END IF;
        v_refusal := CASE
            WHEN NOT v_found THEN 'not_found'
            WHEN NOT r.v2 THEN 'not_a_v2_checkout'
            WHEN r.payment_status = 'success' AND r.provider_payment_id = v_payment THEN NULL
            WHEN r.payment_status = 'success' THEN 'paid_with_another_payment'
            WHEN r.payment_status NOT IN ('pending', 'failed') THEN 'not_recoverable'
            WHEN v_account IS NULL OR v_provider_order IS NULL OR v_order_amount IS NULL OR v_order_currency IS NULL
                 OR v_order_status IS NULL OR v_captured_count IS NULL OR v_payment IS NULL OR v_payment_order IS NULL
                 OR v_payment_status IS NULL OR v_payment_amount IS NULL OR v_payment_currency IS NULL
                 OR v_sha_order IS NULL OR v_sha_payments IS NULL OR v_sha_payment IS NULL OR v_fetched IS NULL
                THEN 'evidence_incomplete'
            WHEN r.created_at > pg_catalog.now() - pg_catalog.make_interval(mins => {RECOVERY_MIN_AGE_MINUTES})
                THEN 'too_recent'
            WHEN EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.outcome = 'completed'
                         AND (e.donation_id = r.id OR e.provider_order_id = r.provider_order_id))
                THEN 'signed_completion_exists'
            WHEN EXISTS (SELECT 1 FROM public.payment_integrity_events e WHERE e.donation_id = r.id
                         OR e.provider_order_id = r.provider_order_id OR e.provider_payment_id = v_payment)
                THEN 'evidence_present'
            WHEN v_account IS DISTINCT FROM r.payment_account THEN 'account_mismatch'
            WHEN v_provider_order IS DISTINCT FROM r.provider_order_id
                 OR v_payment_order IS DISTINCT FROM r.provider_order_id THEN 'order_mismatch'
            WHEN v_order_status NOT IN ('paid', 'attempted') THEN 'order_status'
            WHEN v_captured_count <> 1 THEN 'captured_count'
            WHEN v_payment_status <> 'captured' OR NOT coalesce(v_payment_captured, false) THEN 'not_captured'
            WHEN v_order_currency IS DISTINCT FROM r.currency OR v_payment_currency IS DISTINCT FROM r.currency
                THEN 'currency_mismatch'
            WHEN v_order_amount IS DISTINCT FROM r.amount * 100 OR v_payment_amount IS DISTINCT FROM r.amount * 100
                THEN 'amount_mismatch'
            WHEN EXISTS (SELECT 1 FROM public.donations x WHERE x.provider_payment_id = v_payment AND x.id <> r.id)
                THEN 'payment_in_use'
            WHEN v_enhanced AND (pg_catalog.char_length(pg_catalog.btrim(p_reason)) < {ENHANCED_REASON_MIN}
                                 OR p_amount_ack IS DISTINCT FROM r.amount::text || ' ' || r.currency)
                THEN 'enhanced_review_required'
            WHEN (SELECT pg_catalog.count(*) FROM public.payment_recovery_events e WHERE e.result = 'recovered'
                  AND e.created_at > pg_catalog.now() - pg_catalog.make_interval(hours => 1))
                 >= {RECOVERY_RATE_PER_HOUR} THEN 'rate_limited'
        END;
        IF v_found AND r.payment_status = 'success' AND v_refusal IS NULL THEN
            v_result := 'already_paid';
        ELSIF v_refusal IS NULL THEN
            v_result := 'recovered';
            -- rules.auto_approves (0046) with the ban hold (NV5-7); no !vaani celebration on this path
            v_auto := NOT r.banned AND (r.has_hypersound OR (CASE WHEN r.has_voice THEN r.voice_approval_required
                WHEN r.has_media THEN r.media_approval_required ELSE r.text_approval_required END) IS FALSE);
            UPDATE public.donations SET payment_status = 'success', provider_payment_id = v_payment,
                moderation_status = CASE WHEN v_auto THEN 'auto_approved' ELSE 'pending' END,
                approved_at = CASE WHEN v_auto THEN pg_catalog.now() END,
                approved_by_label = CASE WHEN v_auto THEN 'system' END,
                approved_by_moderator_id = NULL,
                audio_scheduled_at = CASE WHEN v_auto THEN pg_catalog.now()
                    + pg_catalog.make_interval(secs => {AUDIO_DELAY_SECONDS}) END
            WHERE id = r.id;
            -- the follow-ups of a webhook completion (PaymentRepository: outbox.emit, jobs.enqueue), as their SQL.
            -- Replaced by 0054's shared realtime / job / alert writers (P5), which both paths will then call.
            INSERT INTO public.realtime_outbox (streamer_id, channel, event, subject_id, facts, coalesce_key,
                max_attempts)
            VALUES (r.streamer_id, 'dashboard', 'new-donation', r.id, '{{}}'::jsonb, NULL, {OUTBOX_MAX_ATTEMPTS})
            ON CONFLICT (coalesce_key) WHERE status = 'pending' DO NOTHING;
            INSERT INTO public.jobs (kind, dedupe_key, payload, max_attempts, available_at)
            VALUES ('moderator_notify', r.id::text, pg_catalog.jsonb_build_object('donation_id', r.id::text),
                    {JOB_ATTEMPTS["moderator_notify"]}, pg_catalog.now()
                    + pg_catalog.make_interval(secs => CASE WHEN v_auto THEN {AUDIO_DELAY_SECONDS} ELSE 0 END))
            ON CONFLICT (kind, dedupe_key) WHERE status IN ('queued', 'running') DO NOTHING;
            IF v_auto THEN
                INSERT INTO public.jobs (kind, dedupe_key, payload, max_attempts, available_at)
                VALUES ('donation_audio', r.id::text, pg_catalog.jsonb_build_object('donation_id', r.id::text),
                        {JOB_ATTEMPTS["donation_audio"]}, pg_catalog.now())
                ON CONFLICT (kind, dedupe_key) WHERE status IN ('queued', 'running') DO NOTHING;
                INSERT INTO public.realtime_outbox (streamer_id, channel, event, subject_id, facts, coalesce_key,
                    max_attempts)
                VALUES (r.streamer_id, 'goal', 'goal-progress', NULL, '{{}}'::jsonb,
                        'goal-progress:' || r.streamer_id::text, {OUTBOX_MAX_ATTEMPTS}),
                       (r.streamer_id, 'leaderboard', 'leaderboard-updated', NULL, '{{}}'::jsonb,
                        'leaderboard-updated:' || r.streamer_id::text, {OUTBOX_MAX_ATTEMPTS})
                ON CONFLICT (coalesce_key) WHERE status = 'pending' DO NOTHING;
            END IF;
            -- the off-host record (Discord, through the worker's alert loop): ids, codes and hash prefixes only
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('payments', CASE WHEN v_enhanced THEN 'critical' ELSE 'warning' END, 'payment_recovered',
                    pg_catalog.jsonb_build_object('kind', 'payment_recovered', 'donation_id', r.id::text,
                        'order_id', r.order_id, 'provider_order_id', r.provider_order_id, 'payment_id', v_payment,
                        'account', v_account, 'amount_subunits', v_payment_amount::text, 'currency', r.currency,
                        'operator', pg_catalog.left(pg_catalog.btrim(p_operator), 80),
                        'enhanced_review', v_enhanced::text,
                        'order_sha256', pg_catalog.left(pg_catalog.encode(v_sha_order, 'hex'), 16),
                        'payments_sha256', pg_catalog.left(pg_catalog.encode(v_sha_payments, 'hex'), 16),
                        'payment_sha256', pg_catalog.left(pg_catalog.encode(v_sha_payment, 'hex'), 16)));
        END IF;
        IF v_refusal = 'evidence_present' THEN  -- the SEC-06 monitor keeps flagging it: say why recovery refused
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('payments', 'warning', 'manual_review_required',
                    pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object('kind', 'payment_recovery_refused',
                        'refusal', v_refusal, 'donation_id', r.id::text, 'order_id', r.order_id,
                        'provider_order_id', r.provider_order_id, 'payment_id', v_payment,
                        'operator', pg_catalog.left(pg_catalog.btrim(p_operator), 80))));
        END IF;
        INSERT INTO public.payment_recovery_events (donation_id, order_id, provider_order_id, provider_payment_id,
            account, amount_subunits, currency, order_status, provider_status, captured_count, order_sha256,
            payments_sha256, payment_sha256, provider_fetched_at, operator, reason, enhanced_review, result, refusal)
        VALUES (CASE WHEN v_found THEN r.id END, p_order_id, v_provider_order, v_payment, v_account,
                v_payment_amount, v_payment_currency, v_order_status, v_payment_status, v_captured_count,
                v_sha_order, v_sha_payments, v_sha_payment, v_fetched, pg_catalog.btrim(p_operator),
                pg_catalog.btrim(p_reason), v_enhanced, v_result, v_refusal);
        RETURN pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object('result', v_result, 'refusal', v_refusal,
            'donation_id', CASE WHEN v_found THEN r.id::text END, 'auto', v_auto, 'enhanced_review', v_enhanced));
    END $$
"""


def upgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{RECOVERY_ROLE}') THEN
                RAISE EXCEPTION '0053 stopped: role {RECOVERY_ROLE} does not exist; run deploy/postgres/roles.sql '
                                'first (nothing was changed)';
            END IF;
        END $$
    """)

    # ── SEC-08 amount rules: finite values only (NaN sorts above Infinity, so one range refuses all three) ──
    counts = ", ".join(f"count(*) FILTER (WHERE NOT ({_finite(c)}))" for c in FINITE)
    op.execute(f"""
        DO $$
        DECLARE bad bigint[];
        BEGIN
            SELECT ARRAY[{counts}] INTO bad FROM public.donations;
            IF bad[1] + bad[2] + bad[3] > 0 THEN
                RAISE EXCEPTION '0053 stopped: % donation(s) with a non-finite amount, % amount_inr, % exchange_rate_inr '
                                '(NaN or infinite; nothing was changed)', bad[1], bad[2], bad[3];
            END IF;
        END $$
    """)
    for c in FINITE:
        op.execute(f"ALTER TABLE public.donations ADD CONSTRAINT donations_{c}_finite CHECK ({_finite(c)})")

    # ── the evidence: definer-written only, with its signed fingerprint ──
    op.execute("REVOKE INSERT ON public.payment_webhook_events FROM hyperchat_app")
    op.execute("REVOKE INSERT ON public.payment_integrity_events FROM hyperchat_app")
    op.execute("ALTER TABLE public.payment_webhook_events ADD CONSTRAINT payment_webhook_events_signed_body_key "
               "UNIQUE (signed_account, body_sha256)")
    op.execute("ALTER TABLE public.payment_webhook_events ADD CONSTRAINT payment_webhook_events_signed "
               "CHECK (body_sha256 IS NOT NULL AND signed_account IS NOT NULL) NOT VALID")

    # ── SEC-04: the recovery audit ──
    op.execute(f"""
        CREATE TABLE public.payment_recovery_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            donation_id uuid REFERENCES public.donations(id) ON DELETE RESTRICT,
            order_id text NOT NULL CHECK (order_id ~ '^[A-Za-z0-9_-]{{1,100}}$'),
            provider_order_id text CHECK (provider_order_id ~ '^order_[A-Za-z0-9]{{1,40}}$'),
            provider_payment_id text CHECK (provider_payment_id ~ '^pay_[A-Za-z0-9]{{1,40}}$'),
            account text CHECK (account IN ('primary')),
            amount_subunits bigint CHECK (amount_subunits >= 0),
            currency text CHECK (currency ~ '^[A-Z]{{3}}$'),
            order_status text,
            provider_status text,
            captured_count bigint CHECK (captured_count >= 0),
            order_sha256 bytea CHECK (length(order_sha256) = 32),
            payments_sha256 bytea CHECK (length(payments_sha256) = 32),
            payment_sha256 bytea CHECK (length(payment_sha256) = 32),
            provider_fetched_at timestamptz,
            operator text NOT NULL CHECK (char_length(operator) BETWEEN 1 AND 128),
            reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 2000),
            enhanced_review boolean NOT NULL,
            result text NOT NULL CHECK (result IN ('recovered', 'already_paid', 'refused')),
            refusal text CHECK (refusal ~ '^[a-z_]{{1,40}}$'),
            created_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT payment_recovery_refusal CHECK ((result = 'refused') = (refusal IS NOT NULL)),
            CONSTRAINT payment_recovery_recovered CHECK (result <> 'recovered' OR (donation_id IS NOT NULL
                AND provider_status = 'captured' AND provider_payment_id IS NOT NULL AND order_sha256 IS NOT NULL
                AND payments_sha256 IS NOT NULL AND payment_sha256 IS NOT NULL))
        )
    """)
    op.execute("CREATE INDEX payment_recovery_events_created_idx ON public.payment_recovery_events (created_at)")
    op.execute("CREATE TRIGGER payment_recovery_events_guard BEFORE UPDATE OR DELETE ON public.payment_recovery_events "
               "FOR EACH ROW EXECUTE FUNCTION public.payment_evidence_guard()")
    op.execute("CREATE TRIGGER payment_recovery_events_guard_truncate BEFORE TRUNCATE "
               "ON public.payment_recovery_events FOR EACH STATEMENT EXECUTE FUNCTION public.payment_evidence_guard()")

    # ── the donations guard (sorts before donations_credit_writer) ──
    op.execute(GUARD_SQL)
    op.execute("CREATE TRIGGER donations_authenticity_guard BEFORE INSERT OR UPDATE OR DELETE ON public.donations "
               "FOR EACH ROW EXECUTE FUNCTION public.donations_authenticity_guard()")

    # ── the definers ──
    op.execute(RECEIVE_SQL)
    op.execute(RECOVER_SQL)

    # ── privileges: 0007's defaults gave app and worker DML and readonly SELECT on the new table ──
    op.execute(f"REVOKE ALL ON public.payment_recovery_events FROM {EVERYONE}")
    op.execute("REVOKE ALL ON SEQUENCE public.payment_recovery_events_id_seq FROM hyperchat_app, hyperchat_worker")
    op.execute("GRANT SELECT ON public.payment_recovery_events TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {RECEIVE}, {RECOVER}, {GUARD} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECEIVE} TO hyperchat_app")
    op.execute(f"GRANT EXECUTE ON FUNCTION {RECOVER} TO {RECOVERY_ROLE}")
    op.execute(f"GRANT USAGE ON SCHEMA public TO {RECOVERY_ROLE}")
    # register test 31: re-read what was just created and refuse unless owner and ACL are exactly these
    op.execute(f"""
        DO $$
        DECLARE r text; p text;
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE oid = 'public.payment_recovery_events'::regclass
                       AND relowner <> 'hyperchat_owner'::regrole)
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE oid IN ('{RECEIVE}'::regprocedure,
                              '{RECOVER}'::regprocedure, '{GUARD}'::regprocedure)
                          AND proowner <> 'hyperchat_owner'::regrole) THEN
                RAISE EXCEPTION '0053 stopped: a new object is not owned by hyperchat_owner';
            END IF;
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_auth_members m JOIN pg_catalog.pg_roles a ON a.oid = m.member
                       JOIN pg_catalog.pg_roles b ON b.oid = m.roleid
                       WHERE '{RECOVERY_ROLE}' IN (a.rolname, b.rolname)) THEN
                RAISE EXCEPTION '0053 stopped: {RECOVERY_ROLE} has a role membership (it must have none)';
            END IF;
            FOREACH r IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                     'hyperchat_stepup', 'hyperchat_readonly', '{RECOVERY_ROLE}', 'public'] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES',
                                         'TRIGGER'] LOOP
                    IF has_table_privilege(r, 'public.payment_recovery_events', p)
                           <> (r = 'hyperchat_readonly' AND p = 'SELECT')
                       OR (p <> 'SELECT' AND (has_table_privilege(r, 'public.payment_webhook_events', p)
                                              OR has_table_privilege(r, 'public.payment_integrity_events', p)))
                       OR (r = '{RECOVERY_ROLE}' AND (has_table_privilege(r, 'public.donations', p)
                                                      OR has_table_privilege(r, 'public.payment_webhook_events', p)))
                    THEN
                        RAISE EXCEPTION '0053 stopped: % has % beyond the design', r, p;
                    END IF;
                END LOOP;
                IF has_function_privilege(r, '{RECEIVE}', 'EXECUTE') <> (r = 'hyperchat_app')
                   OR has_function_privilege(r, '{RECOVER}', 'EXECUTE') <> (r = '{RECOVERY_ROLE}')
                   OR has_function_privilege(r, '{GUARD}', 'EXECUTE')
                   OR has_sequence_privilege(r, 'public.payment_recovery_events_id_seq', 'USAGE, SELECT, UPDATE')
                   OR has_schema_privilege(r, 'public', 'CREATE') THEN
                    RAISE EXCEPTION '0053 stopped: % holds a function, sequence or schema right beyond the design', r;
                END IF;
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE recoveries bigint; completions bigint;
        BEGIN
            SELECT count(*) INTO recoveries FROM public.payment_recovery_events;
            SELECT count(*) INTO completions FROM public.payment_webhook_events
            WHERE outcome = 'completed' AND body_sha256 IS NOT NULL;
            IF recoveries > 0 THEN
                RAISE EXCEPTION 'downgrade of 0053 stopped: % recovery audit row(s) would be lost (nothing was '
                                'changed)', recoveries;
            END IF;
            IF completions > 0 THEN
                IF coalesce(current_setting('hyperchat.downgrade_override', true), '') <> '0053' THEN
                    RAISE EXCEPTION 'downgrade of 0053 stopped: % donation(s) were completed by the database '
                                    'verifier; set hyperchat.downgrade_override = ''0053'' only on an owner decision '
                                    '(nothing was changed)', completions;
                END IF;
                INSERT INTO public.payment_security_events (kind, operator, detail)
                VALUES ('downgrade_override', left(coalesce(NULLIF(btrim(current_setting('hyperchat.operator', true)),
                        ''), session_user::text), 128),
                        jsonb_build_object('migration', '0053', 'completions', completions));
            END IF;
        END $$
    """)
    op.execute(f"REVOKE USAGE ON SCHEMA public FROM {RECOVERY_ROLE}")
    op.execute(f"DROP FUNCTION {RECOVER}")
    op.execute(f"DROP FUNCTION {RECEIVE}")
    op.execute("DROP TRIGGER donations_authenticity_guard ON public.donations")
    op.execute(f"DROP FUNCTION {GUARD}")
    op.execute("DROP TABLE public.payment_recovery_events")
    op.execute("ALTER TABLE public.payment_webhook_events DROP CONSTRAINT payment_webhook_events_signed, "
               "DROP CONSTRAINT payment_webhook_events_signed_body_key")
    op.execute("GRANT INSERT ON public.payment_integrity_events TO hyperchat_app")
    op.execute("ALTER TABLE public.donations " + ", ".join(f"DROP CONSTRAINT donations_{c}_finite" for c in FINITE))
    op.execute("GRANT INSERT ON public.payment_webhook_events TO hyperchat_app")
