"""Order-lookup redirect (Strix finding 5, security audit, owner 2026-12-01): a stolen runtime credential can no
longer redirect a genuine signed payment to a forged donation, nor forge a donation's INR credit.

Revision ID: 0056
Revises: 0055

The redirect (coordinator-verified against 0053): the receive definer resolves the donation via order_lookup
(razorpay_order_id -> donation_id) and never checked that the locked donation's provider_order_id equals the signed
order; order_lookup had 0007's blanket runtime DML; and donations_authenticity_guard left amount_inr free when
exchange_rate_inr was NULL. So a runtime role could insert a forged pending donation matching the real amount/currency
with a chosen amount_inr, repoint the real order's order_lookup row at it, and let the genuine webhook credit the
forgery. Defense in depth: not internet-reachable (SQLi + credential-leak reviews clean).

Three closes (payment_recover_captured already checks the order both ways and resolves by order_id, so it is unchanged):
1. razorpay_webhook_receive: a captured/failed webhook whose signed order != the locked donation's provider_order_id
   is an order_mismatch - the donation is not touched, the event is recorded, and the refund alert fires (money was
   captured, nothing credited). A legitimate webhook never trips it: checkout writes order_lookup.razorpay_order_id =
   the donation's provider_order_id.
2. order_lookup becomes a scoped relation (I10 verifies its ACL and trigger): REVOKE ALL from every non-owner role and
   PUBLIC, then exactly hyperchat_app SELECT / INSERT / DELETE (repository.py's INSERT and SELECT, maintenance's
   30-day DELETE, which runs as hyperchat_app) and hyperchat_readonly SELECT. No runtime role may UPDATE it (no repoint),
   worker holds nothing, and a BEFORE DELETE guard lets a runtime role delete only rows past 30 days, so a fresh row
   cannot be repointed by DELETE + re-INSERT either.
3. donations_authenticity_guard, runtime INSERT: INR credits its own amount (amount_inr = amount); a non-INR donation
   must carry a fetched exchange_rates row (exchange_rate_id) whose rate for the currency equals exchange_rate_inr and
   is at most RATE_FRESH_DAYS old by the transaction clock (UTC date of now(), never the row's own created_at, which
   the caller supplies), and that is the row checkout uses: the newest by id, or one superseded at most
   RATE_SUPERSEDE_GRACE_MINUTES ago (a fetch landing between checkout's read and its INSERT), so a stolen credential
   cannot pick the most favourable of a week's real rates. Ids follow fetch order: the runtime roles write rates only
   through exchange_rates_record (one row per 20 hours, identity id, fetched_at = now()). 0050's CHECK then ties
   amount_inr to it. The same branch sets created_at := now(): a runtime
   role cannot backdate a donation (the API relies on the column default), so time-windowed totals, rate limits,
   moderation windows and 0046's cutoff cannot be shifted either. Checkout refuses a non-INR donation without a fresh
   fetched rate (payments/service.py), so the built-in rate table can no longer back one.

Owner, ETL and legacy rows are unaffected (the guards key on current_user). Downgrade restores the 0053 bodies, drops
the order_lookup guard and restores 0007's order_lookup grants.
"""

from alembic import op

revision = "0056"
down_revision = "0055"
branch_labels = None
depends_on = None

RATE_FRESH_DAYS = 7  # app.public.exchange_rates.RATE_FRESH_DAYS; a test asserts they are equal
RATE_SUPERSEDE_GRACE_MINUTES = 10  # app.public.exchange_rates.RATE_SUPERSEDE_GRACE_MINUTES; same test
EVERYONE = "hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, PUBLIC"

RECEIVE_NEW = r"""
    CREATE OR REPLACE FUNCTION public.razorpay_webhook_receive(p_raw bytea, p_signature text, p_header_event_id text,
        p_received_at timestamptz, p_moderation jsonb) RETURNS jsonb
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_signers text[]; v_hash bytea; v_event_id text; b json; v_type text; v_entity json; v_order text;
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
        v_event_id := CASE WHEN p_header_event_id ~ '^[A-Za-z0-9_-]{1,64}$' THEN p_header_event_id
                           ELSE 'sha256:' || pg_catalog.encode(v_hash, 'hex') END;  -- same body, same id
        IF EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.provider = 'razorpay'
                   AND e.event_id = v_event_id)
           OR EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.body_sha256 = v_hash
                      AND e.signed_account = ANY (v_signers)) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'duplicate');
        END IF;
        v_type := coalesce((CASE WHEN pg_catalog.json_typeof(b -> 'event') = 'string' THEN (b -> 'event') #>> '{}' END), 'unknown');
        v_entity := b -> 'payload' -> 'payment' -> 'entity';
        IF pg_catalog.json_typeof(v_entity) IS DISTINCT FROM 'object' THEN
            v_entity := NULL;
        END IF;
        v_order := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'order_id') = 'string' THEN (v_entity -> 'order_id') #>> '{}' END);
        IF NOT coalesce(v_order ~ '^order_[A-Za-z0-9]{1,40}$', false) THEN
            v_order := NULL;
        END IF;
        v_payment := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'id') = 'string' THEN (v_entity -> 'id') #>> '{}' END);
        IF NOT coalesce(v_payment ~ '^pay_[A-Za-z0-9]{1,40}$', false) THEN
            v_payment := NULL;
        END IF;
        v_account := v_signers[1];
        v_id := NULL;  -- r is read below on every path: assign it its (NULL) shape first
        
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
            v_found := FOUND;
        BEGIN  -- a subtransaction: a concurrent duplicate undoes everything below
            IF v_type IN ('payment.dispute.created', 'payment.dispute.under_review', 'payment.dispute.action_required', 'payment.dispute.won', 'payment.dispute.lost', 'payment.dispute.closed', 'refund.created', 'refund.processed', 'refund.failed') THEN
                v_p := public.razorpay_integrity_parse(p_raw);
                IF v_p IS NULL THEN
                    v_outcome := 'no_order';
                ELSE
                    PERFORM public.payment_accounting_lock_state();  -- L-1: the state before the donation
                    SELECT dn.id INTO v_id FROM public.donations dn WHERE dn.provider_payment_id = v_p ->> 'payment_id';
                    IF v_id IS NOT NULL THEN
                        v_match := 'payment';
                    ELSIF v_p ->> 'order_id' IS NOT NULL THEN
                        
            v_id := NULL;
            SELECT o.donation_id INTO v_id FROM public.order_lookup o WHERE o.razorpay_order_id = (v_p ->> 'order_id');
            IF v_id IS NULL AND (v_p ->> 'order_id') IS NOT NULL THEN
                SELECT pg_catalog.count(*), (pg_catalog.array_agg(x.id))[1] INTO v_n, v_id
                FROM (SELECT dn.id FROM public.donations dn WHERE dn.provider_order_id = (v_p ->> 'order_id') LIMIT 2) x;
                IF v_n <> 1 THEN
                    v_id := NULL;
                END IF;
            END IF;
                        IF v_id IS NOT NULL THEN
                            v_match := 'order';
                        END IF;
                    END IF;
                    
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
            v_found := FOUND;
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
                
            v_id := NULL;
            SELECT o.donation_id INTO v_id FROM public.order_lookup o WHERE o.razorpay_order_id = v_order;
            IF v_id IS NULL AND v_order IS NOT NULL THEN
                SELECT pg_catalog.count(*), (pg_catalog.array_agg(x.id))[1] INTO v_n, v_id
                FROM (SELECT dn.id FROM public.donations dn WHERE dn.provider_order_id = v_order LIMIT 2) x;
                IF v_n <> 1 THEN
                    v_id := NULL;
                END IF;
            END IF;
                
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
            v_found := FOUND;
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
                ELSIF v_order IS DISTINCT FROM r.provider_order_id THEN  -- redirect: the signed order is not this donation's
                    v_outcome := 'order_mismatch';
                    v_event_donation := r.id;
                    v_capture := v_type = 'payment.captured';  -- money captured, nothing credited: the refund alert
                ELSE
                    v_account := r.account;
                    v_event_donation := r.id;
                    IF v_type = 'payment.failed' THEN
                        v_check := 'failed';
                    ELSE
                        v_status := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'status') = 'string' THEN (v_entity -> 'status') #>> '{}' END);
                        v_currency := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END);
                        v_amount := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'amount') = 'number' AND pg_catalog.btrim((v_entity -> 'amount')::text) ~ '^-?(0|[1-9][0-9]{0,17})$' THEN pg_catalog.btrim((v_entity -> 'amount')::text)::numeric END);
                        IF p_moderation ->> 'app_check' IS NOT NULL
                           AND p_moderation ->> 'app_check' NOT IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found') THEN
                            RAISE EXCEPTION 'unknown cross-check code' USING ERRCODE = 'invalid_parameter_value';
                        END IF;
                        v_check := CASE
                            WHEN p_moderation ->> 'app_check' IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found') THEN p_moderation ->> 'app_check'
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
                                + pg_catalog.make_interval(secs => 10) END
                        WHERE id = r.id;
                        v_result := 'completed';
                    END IF;
                    -- a mismatch is recorded as such, whatever it did to the donation
                    v_outcome := CASE WHEN v_check IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found') THEN v_check ELSE v_result END;
                    -- money was captured but nothing was credited for it: the refund alert (coordinator Q3)
                    v_capture := v_type = 'payment.captured' AND v_check IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found');
                END IF;
                v_result := coalesce(v_result, v_outcome);
            END IF;
            INSERT INTO public.payment_webhook_events (event_id, event_type, account, provider_order_id,
                provider_payment_id, donation_id, outcome, received_at, body_sha256, signed_account)
            VALUES (v_event_id, pg_catalog.left(v_type, 64), v_account, v_order, v_payment, v_event_donation,
                    v_outcome, coalesce(p_received_at, pg_catalog.now()), v_hash, v_account)
            ON CONFLICT DO NOTHING RETURNING id INTO v_event;
            IF v_event IS NULL THEN
                RAISE EXCEPTION 'duplicate webhook event' USING ERRCODE = 'HC053';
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
                            'amount_paise', CASE WHEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'amount') = 'number' AND pg_catalog.btrim((v_entity -> 'amount')::text) ~ '^-?(0|[1-9][0-9]{0,17})$' THEN pg_catalog.btrim((v_entity -> 'amount')::text)::numeric END) >= 0
                                                 THEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'amount') = 'number' AND pg_catalog.btrim((v_entity -> 'amount')::text) ~ '^-?(0|[1-9][0-9]{0,17})$' THEN pg_catalog.btrim((v_entity -> 'amount')::text)::numeric END) END,
                            'currency', CASE WHEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END) ~ '^[A-Z]{3}$'
                                             THEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END) END,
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
        EXCEPTION WHEN SQLSTATE 'HC053' THEN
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
            'amount_paise', CASE WHEN v_capture THEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'amount') = 'number' AND pg_catalog.btrim((v_entity -> 'amount')::text) ~ '^-?(0|[1-9][0-9]{0,17})$' THEN pg_catalog.btrim((v_entity -> 'amount')::text)::numeric END) END,
            'currency', CASE WHEN v_capture AND (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END) ~ '^[A-Z]{3}$'
                             THEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END) END));
    END $$
"""

GUARD_NEW = r"""
    CREATE OR REPLACE FUNCTION public.donations_authenticity_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- current_user, not session_user: inside the receive and recovery definers it is the owner (design §3)
        IF current_user::text IN ('hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle', 'hyperchat_stepup', 'hyperchat_readonly') THEN
            IF TG_OP = 'INSERT' THEN
                IF NEW.payment_status IS DISTINCT FROM 'pending' OR NEW.provider_payment_id IS NOT NULL THEN
                    RAISE EXCEPTION 'payment status is written only by the payment verifier'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                IF NEW.status_token_hash IS NULL OR NEW.status_token_hash !~ '^[0-9a-f]{64}$' THEN
                    RAISE EXCEPTION 'a new donation carries its status token hash'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                -- a runtime role never dates its own donation: created_at is the transaction clock (the API relies on
                -- the column default), so a stolen credential cannot backdate a row into older time windows
                NEW.created_at := pg_catalog.now();
                -- amount_inr may not be forged (Strix finding 5): INR credits its own amount; a non-INR donation must
                -- carry a fetched exchange_rates row (id) whose rate for the currency equals exchange_rate_inr and is
                -- at most 7 days old by the transaction clock (UTC, as checkout's RATE_FRESH_DAYS check), never by a
                -- caller-supplied date, and not superseded for more than RATE_SUPERSEDE_GRACE_MINUTES. 0050's CHECK
                -- then ties amount_inr = round(amount * rate, 2).
                IF NEW.currency = 'INR' THEN
                    IF NEW.amount_inr IS DISTINCT FROM NEW.amount THEN
                        RAISE EXCEPTION 'an INR donation credits its own amount'
                            USING ERRCODE = 'insufficient_privilege';
                    END IF;
                ELSIF NEW.exchange_rate_id IS NULL OR NEW.exchange_rate_inr IS DISTINCT FROM (
                        SELECT CASE NEW.currency
                                   WHEN 'USD' THEN er.usd WHEN 'EUR' THEN er.eur WHEN 'GBP' THEN er.gbp
                                   WHEN 'AED' THEN er.aed WHEN 'AUD' THEN er.aud WHEN 'CAD' THEN er.cad
                                   WHEN 'PHP' THEN er.php END
                        FROM public.exchange_rates er
                        WHERE er.id = NEW.exchange_rate_id
                          AND er.rate_date >= (pg_catalog.now() AT TIME ZONE 'UTC')::date - 7
                          -- and it is the row checkout uses (the newest by id, exchange_rates._LATEST): a row
                          -- superseded more than 10 minutes ago is refused, so a stolen credential cannot pick the
                          -- best of a week's rates; the grace covers a fetch landing between checkout's read and INSERT
                          AND NOT EXISTS (SELECT 1 FROM public.exchange_rates n
                                          WHERE n.id > er.id
                                            AND n.fetched_at < pg_catalog.now() - interval '10 minutes')) THEN
                    RAISE EXCEPTION 'a non-INR donation needs a fresh fetched exchange rate'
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

ORDER_LOOKUP_GUARD = r"""
    CREATE FUNCTION public.order_lookup_delete_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- a runtime role deletes an order_lookup row only after 30 days (maintenance's retention); a fresh row cannot
        -- be repointed by DELETE + re-INSERT to redirect a signed payment (Strix finding 5).
        IF current_user::text IN ('hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle', 'hyperchat_stepup', 'hyperchat_readonly')
           AND OLD.created_at >= now() - interval '30 days' THEN
            RAISE EXCEPTION 'an order_lookup row is deletable only after 30 days'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN OLD;
    END $$
"""

RECEIVE_OLD = r"""
    CREATE OR REPLACE FUNCTION public.razorpay_webhook_receive(p_raw bytea, p_signature text, p_header_event_id text,
        p_received_at timestamptz, p_moderation jsonb) RETURNS jsonb
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_signers text[]; v_hash bytea; v_event_id text; b json; v_type text; v_entity json; v_order text;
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
        v_event_id := CASE WHEN p_header_event_id ~ '^[A-Za-z0-9_-]{1,64}$' THEN p_header_event_id
                           ELSE 'sha256:' || pg_catalog.encode(v_hash, 'hex') END;  -- same body, same id
        IF EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.provider = 'razorpay'
                   AND e.event_id = v_event_id)
           OR EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.body_sha256 = v_hash
                      AND e.signed_account = ANY (v_signers)) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'duplicate');
        END IF;
        v_type := coalesce((CASE WHEN pg_catalog.json_typeof(b -> 'event') = 'string' THEN (b -> 'event') #>> '{}' END), 'unknown');
        v_entity := b -> 'payload' -> 'payment' -> 'entity';
        IF pg_catalog.json_typeof(v_entity) IS DISTINCT FROM 'object' THEN
            v_entity := NULL;
        END IF;
        v_order := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'order_id') = 'string' THEN (v_entity -> 'order_id') #>> '{}' END);
        IF NOT coalesce(v_order ~ '^order_[A-Za-z0-9]{1,40}$', false) THEN
            v_order := NULL;
        END IF;
        v_payment := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'id') = 'string' THEN (v_entity -> 'id') #>> '{}' END);
        IF NOT coalesce(v_payment ~ '^pay_[A-Za-z0-9]{1,40}$', false) THEN
            v_payment := NULL;
        END IF;
        v_account := v_signers[1];
        v_id := NULL;  -- r is read below on every path: assign it its (NULL) shape first
        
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
            v_found := FOUND;
        BEGIN  -- a subtransaction: a concurrent duplicate undoes everything below
            IF v_type IN ('payment.dispute.created', 'payment.dispute.under_review', 'payment.dispute.action_required', 'payment.dispute.won', 'payment.dispute.lost', 'payment.dispute.closed', 'refund.created', 'refund.processed', 'refund.failed') THEN
                v_p := public.razorpay_integrity_parse(p_raw);
                IF v_p IS NULL THEN
                    v_outcome := 'no_order';
                ELSE
                    PERFORM public.payment_accounting_lock_state();  -- L-1: the state before the donation
                    SELECT dn.id INTO v_id FROM public.donations dn WHERE dn.provider_payment_id = v_p ->> 'payment_id';
                    IF v_id IS NOT NULL THEN
                        v_match := 'payment';
                    ELSIF v_p ->> 'order_id' IS NOT NULL THEN
                        
            v_id := NULL;
            SELECT o.donation_id INTO v_id FROM public.order_lookup o WHERE o.razorpay_order_id = (v_p ->> 'order_id');
            IF v_id IS NULL AND (v_p ->> 'order_id') IS NOT NULL THEN
                SELECT pg_catalog.count(*), (pg_catalog.array_agg(x.id))[1] INTO v_n, v_id
                FROM (SELECT dn.id FROM public.donations dn WHERE dn.provider_order_id = (v_p ->> 'order_id') LIMIT 2) x;
                IF v_n <> 1 THEN
                    v_id := NULL;
                END IF;
            END IF;
                        IF v_id IS NOT NULL THEN
                            v_match := 'order';
                        END IF;
                    END IF;
                    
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
            v_found := FOUND;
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
                
            v_id := NULL;
            SELECT o.donation_id INTO v_id FROM public.order_lookup o WHERE o.razorpay_order_id = v_order;
            IF v_id IS NULL AND v_order IS NOT NULL THEN
                SELECT pg_catalog.count(*), (pg_catalog.array_agg(x.id))[1] INTO v_n, v_id
                FROM (SELECT dn.id FROM public.donations dn WHERE dn.provider_order_id = v_order LIMIT 2) x;
                IF v_n <> 1 THEN
                    v_id := NULL;
                END IF;
            END IF;
                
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
            v_found := FOUND;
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
                        v_status := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'status') = 'string' THEN (v_entity -> 'status') #>> '{}' END);
                        v_currency := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END);
                        v_amount := (CASE WHEN pg_catalog.json_typeof(v_entity -> 'amount') = 'number' AND pg_catalog.btrim((v_entity -> 'amount')::text) ~ '^-?(0|[1-9][0-9]{0,17})$' THEN pg_catalog.btrim((v_entity -> 'amount')::text)::numeric END);
                        IF p_moderation ->> 'app_check' IS NOT NULL
                           AND p_moderation ->> 'app_check' NOT IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found') THEN
                            RAISE EXCEPTION 'unknown cross-check code' USING ERRCODE = 'invalid_parameter_value';
                        END IF;
                        v_check := CASE
                            WHEN p_moderation ->> 'app_check' IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found') THEN p_moderation ->> 'app_check'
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
                                + pg_catalog.make_interval(secs => 10) END
                        WHERE id = r.id;
                        v_result := 'completed';
                    END IF;
                    -- a mismatch is recorded as such, whatever it did to the donation
                    v_outcome := CASE WHEN v_check IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found') THEN v_check ELSE v_result END;
                    -- money was captured but nothing was credited for it: the refund alert (coordinator Q3)
                    v_capture := v_type = 'payment.captured' AND v_check IN ('amount_mismatch', 'currency_mismatch', 'payment_mismatch', 'payment_not_found');
                END IF;
                v_result := coalesce(v_result, v_outcome);
            END IF;
            INSERT INTO public.payment_webhook_events (event_id, event_type, account, provider_order_id,
                provider_payment_id, donation_id, outcome, received_at, body_sha256, signed_account)
            VALUES (v_event_id, pg_catalog.left(v_type, 64), v_account, v_order, v_payment, v_event_donation,
                    v_outcome, coalesce(p_received_at, pg_catalog.now()), v_hash, v_account)
            ON CONFLICT DO NOTHING RETURNING id INTO v_event;
            IF v_event IS NULL THEN
                RAISE EXCEPTION 'duplicate webhook event' USING ERRCODE = 'HC053';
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
                            'amount_paise', CASE WHEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'amount') = 'number' AND pg_catalog.btrim((v_entity -> 'amount')::text) ~ '^-?(0|[1-9][0-9]{0,17})$' THEN pg_catalog.btrim((v_entity -> 'amount')::text)::numeric END) >= 0
                                                 THEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'amount') = 'number' AND pg_catalog.btrim((v_entity -> 'amount')::text) ~ '^-?(0|[1-9][0-9]{0,17})$' THEN pg_catalog.btrim((v_entity -> 'amount')::text)::numeric END) END,
                            'currency', CASE WHEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END) ~ '^[A-Z]{3}$'
                                             THEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END) END,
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
        EXCEPTION WHEN SQLSTATE 'HC053' THEN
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
            'amount_paise', CASE WHEN v_capture THEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'amount') = 'number' AND pg_catalog.btrim((v_entity -> 'amount')::text) ~ '^-?(0|[1-9][0-9]{0,17})$' THEN pg_catalog.btrim((v_entity -> 'amount')::text)::numeric END) END,
            'currency', CASE WHEN v_capture AND (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END) ~ '^[A-Z]{3}$'
                             THEN (CASE WHEN pg_catalog.json_typeof(v_entity -> 'currency') = 'string' THEN (v_entity -> 'currency') #>> '{}' END) END));
    END $$
"""

GUARD_OLD = r"""
    CREATE OR REPLACE FUNCTION public.donations_authenticity_guard() RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        -- current_user, not session_user: inside the receive and recovery definers it is the owner (design §3)
        IF current_user::text IN ('hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle', 'hyperchat_stepup', 'hyperchat_readonly') THEN
            IF TG_OP = 'INSERT' THEN
                IF NEW.payment_status IS DISTINCT FROM 'pending' OR NEW.provider_payment_id IS NOT NULL THEN
                    RAISE EXCEPTION 'payment status is written only by the payment verifier'
                        USING ERRCODE = 'insufficient_privilege';
                END IF;
                IF NEW.status_token_hash IS NULL OR NEW.status_token_hash !~ '^[0-9a-f]{64}$' THEN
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


def upgrade() -> None:
    op.execute(RECEIVE_NEW)        # CREATE OR REPLACE: + the order_mismatch branch
    op.execute(GUARD_NEW)          # CREATE OR REPLACE: + the amount_inr / fetched-rate binding
    op.execute(ORDER_LOOKUP_GUARD)
    op.execute("CREATE TRIGGER order_lookup_delete_guard BEFORE DELETE ON public.order_lookup "
               "FOR EACH ROW EXECUTE FUNCTION public.order_lookup_delete_guard()")
    # order_lookup becomes a scoped relation: its exact ACL is re-stated here so I10 verifies it. Only the app writes
    # it (repository.py INSERT/SELECT, maintenance's 30-day DELETE as hyperchat_app); readonly reports on it. UPDATE is
    # gone from every runtime role, and DELETE is gated by the guard above.
    op.execute(f"REVOKE ALL ON public.order_lookup FROM {EVERYONE}")
    op.execute("GRANT SELECT, INSERT, DELETE ON public.order_lookup TO hyperchat_app")
    op.execute("GRANT SELECT ON public.order_lookup TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION public.order_lookup_delete_guard() FROM {EVERYONE}")


def downgrade() -> None:
    op.execute("DROP TRIGGER order_lookup_delete_guard ON public.order_lookup")
    op.execute("DROP FUNCTION public.order_lookup_delete_guard()")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.order_lookup TO hyperchat_app, hyperchat_worker")
    op.execute("GRANT SELECT ON public.order_lookup TO hyperchat_readonly")  # restore 0007's blanket grants
    op.execute(GUARD_OLD)          # restore the 0053 guard body
    op.execute(RECEIVE_OLD)        # restore the 0053 receive body
