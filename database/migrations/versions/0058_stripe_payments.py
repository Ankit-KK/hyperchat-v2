"""Stripe payments: Checkout plus a webhook verified inside PostgreSQL (owner 2026-12-01).

Owner scope: "only here to add stripe payments to system, nothing more". A Stripe Checkout Session, completed only by a
Stripe webhook verified inside PostgreSQL, at the 0052/0053 standard. Refunds, disputes, recovery, the SEC-06 monitor,
FX settlement and the ledger are out of scope.

Revision ID: 0058
Revises: 0057

Stripe's signature scheme (https://docs.stripe.com/webhooks, "Verify signatures manually", read 2026-12-01):
* the Stripe-Signature header holds t=<unix seconds> and one or more v1=<signature>; other schemes (v0) are ignored;
* the signed payload is the timestamp, the character '.', then the raw body, unmodified;
* v1 is an HMAC with SHA-256, keyed with the endpoint's signing secret (it begins with whsec_; the key is the whole
  string as Stripe's libraries use it, e.g. stripe-python WebhookSignature: secret.encode("utf-8"));
* compare in constant time against EVERY v1 (while a rolled secret is still active Stripe sends one v1 per secret);
* Stripe's libraries default to a 5-minute tolerance; each retry is re-signed with a new timestamp.
UNCONFIRMED (examples only, not stated by the docs): v1 is 64 lowercase hex digits (anything else is refused, never
normalised); the id prefixes evt_, cs_, pi_ (each id is checked by prefix and a generous [A-Za-z0-9_] charset).

Objects:
* stripe_webhook_secrets: owner only, modelled on 0052's payment_webhook_secrets. One row per (account, slot); the slot
  is 'current' or 'next' (rotation: provision next, both verify, promote). A retired row verifies nothing. The secret
  must look like whsec_<printable ASCII>. Its audit trigger stripe_webhook_secrets_audit writes payment_security_events
  (detail.provider = 'stripe'; an 8-hex fingerprint, never the value) and refuses any in-place change but a retirement
  or a promotion. Provisioning: database/etl/stripe_webhook_secret.py (no-echo prompt, never argv).
* stripe_webhook_signer(p_raw, p_header) -> jsonb: SECURITY DEFINER (it reads the secrets), EXECUTE hyperchat_app only.
  NULL when no secret is configured (the route answers 503, never 401). Otherwise {"signers": [{account,
  environment}], "reason"}: the header is parsed strictly (exactly one t of 1-10 digits, 1-8 well-formed v1, at most 32
  elements and 4096 characters), the timestamp must be within TOLERANCE_SECONDS of the DATABASE clock (either way), and
  every not-retired secret's HMAC over t || '.' || raw is computed before anything is decided (no early exit); the
  SHA-256 digests of the hex strings are compared, as 0052 does.
* stripe_webhook_receive(p_raw, p_header, p_received_at, p_moderation) -> jsonb: SECURITY DEFINER, EXECUTE
  hyperchat_app only; the second named completion definer for the API (0053's COMPLETION_DEFINERS gains it: the
  donations guard trusts the owner, and database/tests pins the inventory). In one call it verifies (the signer),
  parses the exact raw bytes (strict UTF-8 JSON, valid as jsonb), deduplicates (UNIQUE (provider, event_id) on the
  signed event id, and 0053's (signed_account, body_sha256)), takes lock order L-1, and binds, from SIGNED fields only:
    - livemode to the signing secret's environment (live <-> true), and no Connect 'account' on the event;
    - the Checkout Session (data.object.id) to the donation through order_lookup (insert-only for the API since 0056),
      then the locked donation's payment_provider = 'stripe', its account to the signer, its provider_order_id to the
      session id (0056's rule) and its order_id to the session's client_reference_id;
    - for a completion (checkout.session.completed or .async_payment_succeeded, payment_status 'paid'): the lowercase
      currency to the donation's currency, amount_total to amount x 100 (only the two-decimal currencies checkout
      offers; any other currency is refused, never scaled), and a payment_intent used by no other donation.
  A signed event that fails a binding changes no donation (unlike Razorpay's mismatch, which fails it): it is recorded
  with its outcome, and a paid one writes the refund alert.
  It is the only path that sets a Stripe donation to success (provider_payment_id = the payment_intent id), with the
  same moderation hint (OD-8) and ban hold as Razorpay's; the API writes the outbox / jobs follow-ups and the PAY-15
  settle in the same transaction (PaymentRepository.receive's follow-ups, shared). checkout.session.expired and
  .async_payment_failed move pending -> failed. A paid completion that cannot be credited (unknown session, binding or
  amount mismatch) writes the one critical refund alert, as 0053 does. Every other type is
  recorded as 'ignored'. Only outcomes already in the outcome CHECK are written.
* CHECKs: donations.payment_provider and payment_webhook_events.provider allow 'stripe'; the account columns become
  provider-aware: a Razorpay row keeps its Razorpay accounts, a Stripe row has the account 'stripe' (so no pinned
  Razorpay definer can ever take a Stripe donation for one of its own: account_mismatch).

Downgrade refuses (changing nothing) while a Stripe secret, donation or webhook event exists.
"""

from alembic import op

revision = "0058"
down_revision = "0057"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_stepup, "
            "hyperchat_readonly, hyperchat_payrecovery, hyperchat_paymonitor, hyperchat_alertdelivery, PUBLIC")
SIGNER = "public.stripe_webhook_signer(bytea, text)"
RECEIVE = "public.stripe_webhook_receive(bytea, text, timestamp with time zone, jsonb)"
AUDIT = "public.stripe_webhook_secrets_audit()"
ACCOUNT = "stripe"  # app.payments.stripe.ACCOUNT: the payment_account of every Stripe donation
TOLERANCE_SECONDS = 300  # Stripe's libraries' default (5 minutes); app.payments.stripe.TOLERANCE_SECONDS
WEBHOOK_MAX_BYTES = 262144  # app.payments.service.STRIPE_WEBHOOK_MAX_BYTES (a unit test compares them)
# app.payments.stripe.TWO_DECIMAL = pricing.EXCHANGE_RATES_TO_INR's keys: none is a Stripe zero- or three-decimal
# currency (https://docs.stripe.com/currencies), so amount_total = amount * 100 exactly; nothing else is scaled
TWO_DECIMAL = ("INR", "USD", "EUR", "GBP", "AED", "AUD", "CAD", "PHP")
COMPLETIONS = ("checkout.session.completed", "checkout.session.async_payment_succeeded")
FAILURES = ("checkout.session.expired", "checkout.session.async_payment_failed")
MISMATCHES = ("amount_mismatch", "currency_mismatch", "payment_mismatch")  # all in the 0010 outcome CHECK
DUPLICATE = "HC057"  # internal: a concurrent delivery recorded this event first
# 0053's named completion definers, plus this one (database/tests pins every donations-writing definer against it)
COMPLETION_DEFINERS = ("razorpay_webhook_receive", "payment_recover_captured", "stripe_webhook_receive")


def _lit(values) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _str(e: str) -> str:
    return f"(CASE WHEN pg_catalog.json_typeof({e}) = 'string' THEN ({e}) #>> '{{}}' END)"


def _int(e: str) -> str:
    """The JSON integer token at `e` as numeric, or NULL (5.0, 1e2 and strings are not integers), as 0053."""
    t = f"pg_catalog.btrim(({e})::text)"
    return (f"(CASE WHEN pg_catalog.json_typeof({e}) = 'number' AND {t} ~ '^-?(0|[1-9][0-9]{{0,17}})$' "
            f"THEN {t}::numeric END)")


SECRETS_SQL = f"""
    CREATE TABLE public.stripe_webhook_secrets (
        account text NOT NULL CHECK (account IN ('{ACCOUNT}')),
        slot text NOT NULL CHECK (slot IN ('current', 'next')),
        secret text NOT NULL CHECK (secret ~ '^whsec_[!-~]+$' AND char_length(secret) BETWEEN 22 AND 506),
        environment text NOT NULL CHECK (environment IN ('test', 'live')),
        created_at timestamptz NOT NULL DEFAULT now(),
        created_by text NOT NULL CHECK (char_length(created_by) BETWEEN 1 AND 128),
        retired_at timestamptz,
        PRIMARY KEY (account, slot)
    )
"""

AUDIT_SQL = """
    CREATE FUNCTION public.stripe_webhook_secrets_audit() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_operator text := pg_catalog.left(coalesce(NULLIF(pg_catalog.btrim(
            pg_catalog.current_setting('hyperchat.operator', true)), ''), session_user::text), 128);
        v_row public.stripe_webhook_secrets;
        v_kind text; v_action text;
    BEGIN
        IF TG_OP = 'TRUNCATE' THEN
            INSERT INTO public.payment_security_events (kind, operator, detail)
            VALUES ('secret_retired', v_operator,
                    pg_catalog.jsonb_build_object('provider', 'stripe', 'action', 'truncated'));
            RETURN NULL;
        ELSIF TG_OP = 'INSERT' THEN
            v_row := NEW; v_kind := 'secret_provisioned'; v_action := 'provisioned';
            v_operator := NEW.created_by;
        ELSIF TG_OP = 'DELETE' THEN
            v_row := OLD; v_kind := 'secret_retired'; v_action := 'deleted';
        ELSIF OLD.retired_at IS NULL AND NEW.retired_at IS NOT NULL
              AND (pg_catalog.to_jsonb(NEW) - 'retired_at') = (pg_catalog.to_jsonb(OLD) - 'retired_at') THEN
            v_row := NEW; v_kind := 'secret_retired'; v_action := 'retired';
        ELSIF OLD.slot = 'next' AND NEW.slot = 'current' AND OLD.retired_at IS NULL
              AND (pg_catalog.to_jsonb(NEW) - 'slot') = (pg_catalog.to_jsonb(OLD) - 'slot') THEN
            v_row := NEW; v_kind := 'secret_promoted'; v_action := 'promoted';
        ELSE
            RAISE EXCEPTION 'a webhook secret is never changed in place: provision a next one, promote it, or '
                            'retire it' USING ERRCODE = 'insufficient_privilege';
        END IF;
        INSERT INTO public.payment_security_events (kind, account, slot, secret_sha256_prefix, operator, detail)
        VALUES (v_kind, v_row.account, v_row.slot,
                pg_catalog.left(pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(v_row.secret, 'UTF8')),
                                                  'hex'), 8),
                v_operator, pg_catalog.jsonb_build_object('provider', 'stripe', 'action', v_action));
        RETURN NULL;
    END $$
"""

SIGNER_SQL = f"""
    CREATE FUNCTION public.stripe_webhook_signer(p_raw bytea, p_header text) RETURNS jsonb
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        r record; e text; v_elems text[]; v_key text; v_value text; v_t text; v_reason text;
        v_presented bytea[] := '{{}}'; v_digest bytea; v_rows integer := 0; v_signers jsonb := '[]'::jsonb;
    BEGIN
        -- the header, strictly: k=v elements, exactly one t, 1-8 v1 of 64 lowercase hex; v0 and others ignored
        IF p_raw IS NULL OR p_header IS NULL OR pg_catalog.char_length(p_header) > 4096 THEN
            v_reason := 'malformed_header';
        ELSE
            v_elems := pg_catalog.string_to_array(p_header, ',');
            IF pg_catalog.cardinality(v_elems) > 32 THEN
                v_reason := 'malformed_header';
            ELSE
                FOREACH e IN ARRAY v_elems LOOP
                    IF e IS NULL OR e !~ '^[a-z0-9]{{1,16}}=[^=[:space:][:cntrl:]]{{1,255}}$' THEN
                        v_reason := 'malformed_header';
                        EXIT;
                    END IF;
                    v_key := pg_catalog.split_part(e, '=', 1);
                    v_value := pg_catalog.split_part(e, '=', 2);
                    IF v_key = 't' THEN
                        IF v_t IS NOT NULL OR v_value !~ '^[0-9]{{1,10}}$' THEN
                            v_reason := 'malformed_header';
                            EXIT;
                        END IF;
                        v_t := v_value;
                    ELSIF v_key = 'v1' THEN
                        IF v_value !~ '^[0-9a-f]{{64}}$' THEN  -- refused, never normalised (as 0052)
                            v_reason := 'malformed_header';
                            EXIT;
                        END IF;
                        v_presented := v_presented || pg_catalog.sha256(pg_catalog.convert_to(v_value, 'UTF8'));
                    END IF;
                END LOOP;
            END IF;
            IF v_reason IS NULL AND (v_t IS NULL OR pg_catalog.cardinality(v_presented) NOT BETWEEN 1 AND 8) THEN
                v_reason := 'malformed_header';
            END IF;
            -- the tolerance against the database clock, either way (a future timestamp is refused too)
            IF v_reason IS NULL AND pg_catalog.abs(EXTRACT(EPOCH FROM pg_catalog.clock_timestamp())
                                                   - v_t::numeric) > {TOLERANCE_SECONDS} THEN
                v_reason := 'stale_timestamp';
            END IF;
        END IF;
        FOR r IN SELECT s.account, s.environment, s.secret FROM public.stripe_webhook_secrets s
                 WHERE s.retired_at IS NULL ORDER BY s.account, s.slot LOOP
            v_rows := v_rows + 1;
            -- every row's HMAC first, then the decision: the work does not depend on which row matches
            v_digest := pg_catalog.sha256(pg_catalog.convert_to(pg_catalog.encode(public.kyc_hmac_sha256(
                pg_catalog.convert_to(r.secret, 'UTF8'),
                pg_catalog.convert_to(coalesce(v_t, '') || '.', 'UTF8') || coalesce(p_raw, ''::bytea)), 'hex'), 'UTF8'));
            IF v_reason IS NULL AND v_digest = ANY (v_presented) THEN
                v_signers := v_signers || pg_catalog.jsonb_build_object('account', r.account,
                                                                        'environment', r.environment);
            END IF;
        END LOOP;
        IF v_rows = 0 THEN
            RETURN NULL;  -- no secret configured: the caller answers 503, never 401
        END IF;
        RETURN pg_catalog.jsonb_build_object('signers', v_signers, 'reason', CASE WHEN v_reason IS NOT NULL
            THEN v_reason WHEN pg_catalog.jsonb_array_length(v_signers) = 0 THEN 'bad_signature' END);
    END $$
"""

_O = "v_obj"
RECEIVE_SQL = f"""
    CREATE FUNCTION public.stripe_webhook_receive(p_raw bytea, p_header text, p_received_at timestamptz,
        p_moderation jsonb) RETURNS jsonb
    LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        v_sig jsonb; v_all text[]; v_signers text[]; v_live boolean; v_hash bytea; b json; v_event_id text;
        v_type text; {_O} json; v_session text; v_intent text; v_paid text; v_currency text; v_amount numeric;
        v_id uuid; r record; v_found boolean := false; v_account text; v_outcome text; v_result text; v_event uuid;
        v_event_donation uuid; v_auto boolean := false; v_vaani boolean := false; v_check text;
        v_capture boolean := false; v_alerted boolean := false; v_paid_with text; v_completion boolean;
    BEGIN
        IF p_raw IS NULL OR pg_catalog.octet_length(p_raw) > {WEBHOOK_MAX_BYTES} THEN
            RETURN pg_catalog.jsonb_build_object('result', 'malformed');
        END IF;
        v_sig := public.stripe_webhook_signer(p_raw, p_header);
        IF v_sig IS NULL THEN
            RETURN pg_catalog.jsonb_build_object('result', 'no_secret');  -- the route answers 503, never 401
        END IF;
        IF pg_catalog.jsonb_array_length(v_sig -> 'signers') = 0 THEN
            RETURN pg_catalog.jsonb_build_object('result', 'bad_signature', 'reason', v_sig ->> 'reason');
        END IF;
        BEGIN  -- strict UTF-8 JSON valid as jsonb too
            b := pg_catalog.convert_from(p_raw, 'UTF8')::json;
            PERFORM b::jsonb;
        EXCEPTION WHEN data_exception OR program_limit_exceeded THEN
            RETURN pg_catalog.jsonb_build_object('result', 'malformed');
        END;
        IF pg_catalog.json_typeof(b) IS DISTINCT FROM 'object' THEN
            RETURN pg_catalog.jsonb_build_object('result', 'malformed');
        END IF;
        v_event_id := {_str("b -> 'id'")};
        IF NOT coalesce(v_event_id ~ '^evt_[A-Za-z0-9_]{{1,250}}$', false) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'malformed');
        END IF;
        v_hash := pg_catalog.sha256(p_raw);
        SELECT pg_catalog.array_agg(DISTINCT s ->> 'account') INTO v_all
        FROM pg_catalog.jsonb_array_elements(v_sig -> 'signers') s;
        IF EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.provider = 'stripe'
                   AND e.event_id = v_event_id)
           OR EXISTS (SELECT 1 FROM public.payment_webhook_events e WHERE e.body_sha256 = v_hash
                      AND e.signed_account = ANY (v_all)) THEN
            RETURN pg_catalog.jsonb_build_object('result', 'duplicate');
        END IF;
        -- livemode binds the signing secret's environment; a Connect event (account set) is never ours
        v_live := CASE WHEN pg_catalog.json_typeof(b -> 'livemode') = 'boolean' THEN (b ->> 'livemode')::boolean END;
        SELECT pg_catalog.array_agg(DISTINCT s ->> 'account') INTO v_signers
        FROM pg_catalog.jsonb_array_elements(v_sig -> 'signers') s
        WHERE s ->> 'environment' = CASE WHEN v_live THEN 'live' WHEN NOT v_live THEN 'test' END
          AND coalesce(pg_catalog.json_typeof(b -> 'account'), 'null') = 'null';
        v_signers := coalesce(v_signers, '{{}}');
        v_account := v_all[1];
        v_type := coalesce({_str("b -> 'type'")}, 'unknown');
        v_completion := v_type IN {_lit(COMPLETIONS)};
        {_O} := b -> 'data' -> 'object';
        IF pg_catalog.json_typeof({_O}) IS DISTINCT FROM 'object'
           OR {_str(f"{_O} -> 'object'")} IS DISTINCT FROM 'checkout.session' THEN
            {_O} := NULL;
        END IF;
        v_session := {_str(f"{_O} -> 'id'")};
        IF NOT coalesce(v_session ~ '^cs_[A-Za-z0-9_]{{1,250}}$', false) THEN
            v_session := NULL;
        END IF;
        v_intent := {_str(f"{_O} -> 'payment_intent'")};
        IF NOT coalesce(v_intent ~ '^pi_[A-Za-z0-9_]{{1,250}}$', false) THEN
            v_intent := NULL;
        END IF;
        v_paid := {_str(f"{_O} -> 'payment_status'")};
        v_id := NULL;  -- r is read below on every path: assign it its (NULL) shape first
        SELECT dn.id, dn.streamer_id, dn.order_id, dn.provider_order_id, dn.amount, dn.currency::text AS currency,
               dn.payment_status, dn.provider_payment_id, dn.payment_provider, dn.payment_account AS account,
               dn.legacy_source_table IS NOT NULL AS imported,
               EXISTS (SELECT 1 FROM public.banned_donors bd WHERE bd.streamer_id = dn.streamer_id
                       AND bd.is_active = true AND bd.donor_name_lower = pg_catalog.lower(dn.donor_name)) AS banned
            INTO r FROM public.donations dn WHERE dn.id = v_id;
        BEGIN  -- a subtransaction: a concurrent duplicate undoes everything below
            IF v_type NOT IN {_lit(COMPLETIONS + FAILURES)} THEN
                v_outcome := 'ignored';
            ELSIF v_session IS NULL THEN
                v_outcome := 'no_order';
            ELSIF pg_catalog.cardinality(v_signers) = 0 THEN
                v_outcome := 'account_mismatch';  -- livemode is not the signing secret's environment, or Connect
            ELSE
                PERFORM public.payment_accounting_lock_state();  -- L-1: the state before the donation
                SELECT o.donation_id INTO v_id FROM public.order_lookup o WHERE o.razorpay_order_id = v_session;
                SELECT dn.id, dn.streamer_id, dn.order_id, dn.provider_order_id, dn.amount,
                       dn.currency::text AS currency, dn.payment_status, dn.provider_payment_id, dn.payment_provider,
                       dn.payment_account AS account, dn.legacy_source_table IS NOT NULL AS imported,
                       EXISTS (SELECT 1 FROM public.banned_donors bd WHERE bd.streamer_id = dn.streamer_id
                               AND bd.is_active = true AND bd.donor_name_lower = pg_catalog.lower(dn.donor_name))
                           AS banned
                    INTO r FROM public.donations dn WHERE dn.id = v_id FOR UPDATE OF dn;
                v_found := FOUND;
                v_event_donation := CASE WHEN v_found THEN r.id END;
                IF NOT v_found OR r.imported THEN
                    v_outcome := 'unknown_order';
                    v_capture := v_completion AND v_paid = 'paid';
                ELSIF r.payment_provider IS DISTINCT FROM 'stripe'
                      OR NOT coalesce(r.account = ANY (v_signers), false) THEN
                    v_outcome := 'account_mismatch';
                ELSIF v_session IS DISTINCT FROM r.provider_order_id
                      OR {_str(f"{_O} -> 'client_reference_id'")} IS DISTINCT FROM r.order_id THEN
                    v_outcome := 'payment_mismatch';  -- the signed session is not this donation's (0056's rule)
                    v_capture := v_completion AND v_paid = 'paid';
                ELSIF v_completion AND v_paid IS DISTINCT FROM 'paid' THEN
                    v_outcome := 'ignored';  -- completed but not yet paid: async_payment_succeeded follows
                ELSE
                    v_account := r.account;
                    IF NOT v_completion THEN
                        v_check := 'failed';
                    ELSE
                        v_currency := {_str(f"{_O} -> 'currency'")};
                        v_amount := {_int(f"{_O} -> 'amount_total'")};
                        v_check := CASE
                            WHEN NOT coalesce(v_currency ~ '^[a-z]{{3}}$', false)
                                 OR pg_catalog.upper(v_currency) IS DISTINCT FROM r.currency
                                 OR r.currency NOT IN {_lit(TWO_DECIMAL)} THEN 'currency_mismatch'
                            WHEN v_amount IS DISTINCT FROM r.amount * 100 THEN 'amount_mismatch'
                            WHEN v_intent IS NULL OR EXISTS (SELECT 1 FROM public.donations x
                                 WHERE x.provider_payment_id = v_intent AND x.id <> r.id) THEN 'payment_mismatch'
                            ELSE 'captured' END;
                    END IF;
                    IF r.payment_status = 'success' THEN
                        v_result := 'already_paid';
                        v_paid_with := r.provider_payment_id;
                    ELSIF v_check IN {_lit(MISMATCHES)} THEN
                        v_result := v_check;  -- refused: the donation is not touched (the event and alert record it)
                    ELSIF v_check = 'failed' THEN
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
                        UPDATE public.donations SET payment_status = 'success', provider_payment_id = v_intent,
                            moderation_status = CASE WHEN v_auto OR v_vaani THEN 'auto_approved' ELSE 'pending' END,
                            approved_at = CASE WHEN v_auto OR v_vaani THEN pg_catalog.now() END,
                            approved_by_label = CASE WHEN v_auto OR v_vaani THEN 'system' END,
                            approved_by_moderator_id = NULL,
                            audio_scheduled_at = CASE WHEN v_auto THEN pg_catalog.now()
                                + pg_catalog.make_interval(secs => 10) END
                        WHERE id = r.id;
                        v_result := 'completed';
                    END IF;
                    v_outcome := CASE WHEN v_check IN {_lit(MISMATCHES)} THEN v_check ELSE v_result END;
                    -- money was taken but nothing was credited for it: the refund alert (as 0053)
                    v_capture := v_completion AND v_check IN {_lit(MISMATCHES)};
                END IF;
            END IF;
            v_result := coalesce(v_result, v_outcome);
            INSERT INTO public.payment_webhook_events (provider, event_id, event_type, account, provider_order_id,
                provider_payment_id, donation_id, outcome, received_at, body_sha256, signed_account)
            VALUES ('stripe', v_event_id, pg_catalog.left(v_type, 64), v_account, v_session, v_intent,
                    v_event_donation, v_outcome, coalesce(p_received_at, pg_catalog.now()), v_hash, v_account)
            ON CONFLICT DO NOTHING RETURNING id INTO v_event;
            IF v_event IS NULL THEN
                RAISE EXCEPTION 'duplicate webhook event' USING ERRCODE = '{DUPLICATE}';
            END IF;
            IF v_capture THEN
                -- the refund alert, as the owner in THIS transaction, once per payment (0053's advisory key)
                PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(
                    'hyperchat:captured-without-donation:' || coalesce(v_intent, v_session), 0));
                IF NOT EXISTS (SELECT 1 FROM public.system_alerts a
                               WHERE a.context ->> 'kind' = 'captured_without_donation'
                                 AND a.context ->> 'payment_id' = coalesce(v_intent, v_session)) THEN
                    INSERT INTO public.system_alerts (source, severity, message, context)
                    VALUES ('payments', 'critical', 'refund_required', pg_catalog.jsonb_strip_nulls(
                        pg_catalog.jsonb_build_object('kind', 'captured_without_donation', 'provider', 'stripe',
                            'payment_id', coalesce(v_intent, v_session), 'order_id', v_session,
                            'account', v_account, 'event_type', pg_catalog.left(v_type, 64),
                            'amount_paise', CASE WHEN {_int(f"{_O} -> 'amount_total'")} >= 0
                                                 THEN {_int(f"{_O} -> 'amount_total'")} END,
                            'currency', CASE WHEN {_str(f"{_O} -> 'currency'")} ~ '^[a-z]{{3}}$'
                                             THEN pg_catalog.upper({_str(f"{_O} -> 'currency'")}) END,
                            'donation_id', v_event_donation::text)));
                    v_alerted := true;
                END IF;
            END IF;
        EXCEPTION WHEN SQLSTATE '{DUPLICATE}' THEN
            RETURN pg_catalog.jsonb_build_object('result', 'duplicate');
        END;
        RETURN pg_catalog.jsonb_strip_nulls(pg_catalog.jsonb_build_object(
            'result', v_result, 'outcome', v_outcome, 'event_type', pg_catalog.left(v_type, 64),
            'account', v_account, 'provider_order_id', v_session, 'provider_payment_id', v_intent,
            'donation_id', v_event_donation::text, 'streamer_id', CASE WHEN v_found THEN r.streamer_id::text END,
            'order_id', CASE WHEN v_found THEN r.order_id END, 'imported', CASE WHEN v_found THEN r.imported END,
            'auto', v_auto, 'vaani', v_vaani, 'paid_with', v_paid_with, 'integrity', false,
            'captured_without_donation', v_capture, 'alerted', v_alerted));
    END $$
"""

# the provider-aware account CHECKs (constraint name -> (table, upgraded expression, 0056's expression))
CHECKS = {
    "donations_payment_provider_check": (
        "donations", "payment_provider IN ('razorpay', 'stripe')", "payment_provider IN ('razorpay')"),
    "donations_payment_account_check": (
        "donations", f"payment_account IS NULL OR (payment_provider = 'razorpay' AND payment_account IN ('primary')) "
                     f"OR (payment_provider = 'stripe' AND payment_account = '{ACCOUNT}')",
        "payment_account IN ('primary')"),
    "payment_webhook_events_provider_check": (
        "payment_webhook_events", "provider IN ('razorpay', 'stripe')", "provider IN ('razorpay')"),
    "payment_webhook_events_account_check": (
        "payment_webhook_events", f"(provider = 'razorpay' AND account IN ('primary', 'secondary')) "
                                  f"OR (provider = 'stripe' AND account = '{ACCOUNT}')",
        "account IN ('primary', 'secondary')"),
    "payment_webhook_events_signed_account_check": (
        "payment_webhook_events", f"signed_account IS NULL OR (provider = 'razorpay' AND signed_account IN ('primary')) "
                                  f"OR (provider = 'stripe' AND signed_account = '{ACCOUNT}')",
        "signed_account IN ('primary')"),
}


def _checks(index: int) -> None:
    for name, spec in CHECKS.items():
        op.execute(f"ALTER TABLE public.{spec[0]} DROP CONSTRAINT {name}, ADD CONSTRAINT {name} CHECK ({spec[index]})")


def upgrade() -> None:
    _checks(1)
    op.execute(SECRETS_SQL)
    op.execute(AUDIT_SQL)
    op.execute("CREATE TRIGGER stripe_webhook_secrets_audit AFTER INSERT OR UPDATE OR DELETE "
               "ON public.stripe_webhook_secrets FOR EACH ROW EXECUTE FUNCTION public.stripe_webhook_secrets_audit()")
    op.execute("CREATE TRIGGER stripe_webhook_secrets_audit_truncate AFTER TRUNCATE "
               "ON public.stripe_webhook_secrets FOR EACH STATEMENT "
               "EXECUTE FUNCTION public.stripe_webhook_secrets_audit()")
    op.execute(SIGNER_SQL)
    op.execute(RECEIVE_SQL)

    # ── privileges: 0007's default privileges gave app and worker DML and readonly SELECT on the new table ──
    op.execute(f"REVOKE ALL ON public.stripe_webhook_secrets FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {SIGNER}, {RECEIVE}, {AUDIT} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNER}, {RECEIVE} TO hyperchat_app")
    # re-read what was just created and refuse unless owner and ACL are exactly these (0052 / 0053's self-check)
    op.execute(f"""
        DO $$
        DECLARE r text; p text;
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE oid = 'public.stripe_webhook_secrets'::regclass
                       AND relowner <> 'hyperchat_owner'::regrole)
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE oid IN ('{SIGNER}'::regprocedure,
                              '{RECEIVE}'::regprocedure, '{AUDIT}'::regprocedure)
                          AND proowner <> 'hyperchat_owner'::regrole) THEN
                RAISE EXCEPTION '0058 stopped: a new object is not owned by hyperchat_owner';
            END IF;
            FOREACH r IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                     'hyperchat_stepup', 'hyperchat_readonly', 'hyperchat_payrecovery',
                                     'hyperchat_paymonitor', 'hyperchat_alertdelivery', 'public'] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES',
                                         'TRIGGER'] LOOP
                    IF has_table_privilege(r, 'public.stripe_webhook_secrets', p) THEN
                        RAISE EXCEPTION '0058 stopped: % has % on the Stripe webhook secrets', r, p;
                    END IF;
                END LOOP;
                IF has_function_privilege(r, '{SIGNER}', 'EXECUTE') <> (r = 'hyperchat_app')
                   OR has_function_privilege(r, '{RECEIVE}', 'EXECUTE') <> (r = 'hyperchat_app')
                   OR has_function_privilege(r, '{AUDIT}', 'EXECUTE') THEN
                    RAISE EXCEPTION '0058 stopped: % holds a function right beyond the design', r;
                END IF;
            END LOOP;
        END $$
    """)


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE secrets bigint; donations bigint; events bigint;
        BEGIN
            SELECT count(*) INTO secrets FROM public.stripe_webhook_secrets;
            SELECT count(*) INTO donations FROM public.donations WHERE payment_provider = 'stripe';
            SELECT count(*) INTO events FROM public.payment_webhook_events WHERE provider = 'stripe';
            IF secrets > 0 OR donations > 0 OR events > 0 THEN
                RAISE EXCEPTION 'downgrade of 0058 stopped: % Stripe webhook secret(s), % Stripe donation(s), % Stripe '
                                'webhook event(s) would be lost or invalid (nothing was changed)',
                                secrets, donations, events;
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {RECEIVE}")
    op.execute(f"DROP FUNCTION {SIGNER}")
    op.execute("DROP TABLE public.stripe_webhook_secrets")
    op.execute(f"DROP FUNCTION {AUDIT}")
    _checks(2)
