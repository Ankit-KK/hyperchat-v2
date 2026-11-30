"""Payment authenticity, stage P2 (owner 2026-11-29, SEC-01 and SEC-07): inert database objects. Nothing here changes
what any release does: no runtime code calls them until the shadow comparison is switched on (it is off by default),
and enforcement is 0053.

Revision ID: 0052
Revises: 0051

Design of record: 0052-FINAL-REGISTER.md (wins) and 0052-DESIGN-rev2.md §4-§6; the verifier entry is P0 §4.1.

SEC-01, the webhook secrets, owner only:
* payment_webhook_secrets: one row per (account, slot). The slot is 'current' or 'next': rotation provisions 'next',
  both verify, and promotion makes 'next' the 'current' (the old current row is deleted). A retired row
  (retired_at set) verifies nothing. The secret is 16-512 characters. 0007's default privileges would give app and
  worker DML and readonly SELECT, so every runtime role and PUBLIC is revoked explicitly: only the owner can read it.
* payment_security_events: the append-only security audit (it was called payment_secret_events in the design).
  kind is one of secret_provisioned | secret_promoted | secret_retired | downgrade_override | enforcement_gate. It holds
  an 8-hex prefix of sha256(secret) to tell versions apart, never a value. hyperchat_readonly may SELECT it (the
  verifier and operator reports); no API or worker code reads it in 0052 or 0053, so hyperchat_app gets nothing.
  0029's payment_evidence_guard refuses UPDATE, DELETE and TRUNCATE of recorded rows.
* payment_webhook_secrets_audit(): AFTER each row change writes the audit row. A change other than a retirement
  (retired_at NULL -> set) or a promotion (slot next -> current, nothing else changed) is refused. TRUNCATE is
  audited too.
* Provisioning: database/etl/razorpay_webhook_secret.py (the owner's CLI, through the migrator; never argv, never
  printed). Nothing is provisioned by this migration.

The database verifier, called by nothing yet:
* razorpay_webhook_signer(p_raw, p_signature) -> text[]: SECURITY DEFINER (it reads the secrets), search_path
  pg_catalog, pg_temp, EXECUTE hyperchat_app only (for the shadow comparison). It returns the accounts whose
  not-retired secret signs the exact raw bytes, or NULL when no secret is configured. Every row's HMAC is computed
  before anything is decided (no early exit). The digests of the hex strings are compared, as in 0022. The
  signature must be exactly 64 hex digits in either case, as razorpay.signature_matches requires. There is no btrim:
  a padded header is a bad signature (test 34). This supersedes rev2 §5.6's lower(btrim(...)).
* razorpay_integrity_parse(p_raw) -> jsonb: not a definer (it reads no table), IMMUTABLE, EXECUTE hyperchat_app only.
  It is a field-for-field port of integrity.parse over the raw body. It returns NULL wherever Python returns None,
  and also for a body that is not strict UTF-8 JSON valid as jsonb, which the webhook route refuses as malformed
  (razorpay.webhook_json: no BOM, NaN, Infinity, NUL or unpaired surrogate). Numbers are read
  from the json (not jsonb) token text, so 1e2 or 5.0 is never an integer. respond_by and provider_event_at are the
  epoch seconds. The two-decimal currency list is pricing.EXCHANGE_RATES_TO_INR's keys (a unit test pins it).
* kyc_hmac_sha256 (0022) is unchanged. The PAY-15 verifier adopts it from this head on: owner only, STRICT,
  IMMUTABLE. Its EXECUTE is revoked again from every role here, which changes nothing and states its ACL in this text.

Evidence columns, NULL and unused until 0053: payment_webhook_events.body_sha256 (32 bytes) and signed_account
(an account id). No UNIQUE yet: (signed_account, body_sha256) deduplication is 0053's.

SEC-07 (mechanism (b), owner 2026-11-29): two CHECKs on donations.
* donations_status_token_hash_format: status_token_hash IS NULL OR status_token_hash ~ '^[0-9a-f]{64}$'.
* donations_upload_token_hash_unused: upload_token_hash IS NULL. The legacy values are retired first (owner
  2026-11-30): one UPDATE sets every non-NULL upload_token_hash to NULL (count in a NOTICE). No runtime path reads or
  writes the column; donor uploads authorize only through app.security.upload_grant. The UPDATE changes no money
  column, and 0052 stops if credits, the credit audit, donor totals or accounting rows differ after it. The downgrade
  drops the CHECK only and cannot bring the cleared values back (they are obsolete); the real rollback is restoring
  the pre-migration backup.
Every existing row must already satisfy both. A DO block counts the violations first and stops with a readable
message, and ADD CONSTRAINT (validated, not NOT VALID) then rescans every row. The freeze guard is 0053's.

SEC-08 (owner 2026-11-30; items 1 and 2, item 3 is 0053's):
* payout_accounts: SELECT, INSERT, UPDATE and DELETE revoked from hyperchat_app and hyperchat_worker (0007's grant).
  No code in backend/app reads or writes it (payouts are out of scope for V2, D2); the cutover ETL loads it as
  hyperchat_owner; readonly keeps its SELECT. 0006's BEFORE UPDATE trigger did not stop a DELETE + INSERT.
* donations_amount_positive (amount > 0 AND amount = round(amount, 2): checkout's own rule, so no sub-paise amount
  can reach 0032's division by (amount * 100)::bigint) and donations_amount_inr_positive (amount_inr > 0; it is
  numeric(12,2)). Existing rows are pre-checked as for SEC-07, and the upgrade stops, changing nothing, on a bad one.

Carried-over hardening:
* exchange_rates_record (0050) also refuses NaN and +-Infinity (check_violation). PostgreSQL orders NaN above every
  number, so "<= 0" let NaN through on an empty table, and Infinity failed only as a numeric overflow. The rest is
  0050's text, rendered from 0050 itself.
* user_signups_runtime_unconfirmed (0051) becomes an allow-list. Only hyperchat_owner and hyperchat_migrator sessions
  may insert a confirmed application; every other session_user's insert is stored unconfirmed, not only app and
  worker's.

Downgrade refuses (changing nothing) while a secret, a security event or a filled evidence column exists. Otherwise
it restores 0050's and 0051's function bodies and drops what 0052 added.
"""

import importlib.util
import pathlib
import types

from alembic import op

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None

EVERYONE = ("hyperchat_app, hyperchat_worker, hyperchat_auth, hyperchat_lifecycle, hyperchat_readonly, "
            "hyperchat_stepup, PUBLIC")
SP = "SET search_path = pg_catalog, pg_temp"
SIGNER = "public.razorpay_webhook_signer(bytea, text)"
PARSE = "public.razorpay_integrity_parse(bytea)"
AUDIT = "public.payment_webhook_secrets_audit()"
HMAC = "public.kyc_hmac_sha256(bytea, bytea)"
ACCOUNTS = "('primary')"  # donations_payment_account_check (0018)
SECURITY_KINDS = "('secret_provisioned', 'secret_promoted', 'secret_retired', 'downgrade_override', 'enforcement_gate')"
# app.public.pricing.EXCHANGE_RATES_TO_INR's keys = verify.PRODUCER_CURRENCIES (integrity._refund_snapshot's set)
SNAPSHOT_CURRENCIES = ("INR", "USD", "EUR", "GBP", "AED", "AUD", "CAD", "PHP")
DISPUTE_EVENTS = {"payment.dispute.created": "open", "payment.dispute.under_review": "under_review",
                  "payment.dispute.action_required": "action_required", "payment.dispute.won": "won",
                  "payment.dispute.lost": "lost", "payment.dispute.closed": "closed"}  # integrity.DISPUTE_EVENTS
REFUND_EVENTS = {"refund.created": "pending", "refund.processed": "processed",
                 "refund.failed": "failed"}  # integrity.REFUND_EVENTS
PHASES = ("fraud", "retrieval", "chargeback", "pre_arbitration", "arbitration")  # integrity.PHASES
EPOCH_MAX = 4102444800  # integrity._EPOCH_MAX
INT_DIGITS = 4300  # razorpay.INT_DIGITS: a longer JSON integer is not an integer to webhook_json
# Every money figure the donations triggers can write, as one text value (compared before and after a bulk UPDATE)
CREDIT_FINGERPRINT = ("concat_ws('|', (SELECT count(*) || ':' || coalesce(sum(credited_inr), 0) FROM public.donations), "
                      "(SELECT count(*) || ':' || coalesce(sum(delta_inr), 0) FROM public.donation_credit_events), "
                      "(SELECT count(*) || ':' || coalesce(sum(total_amount), 0) || ':' || coalesce(sum(donation_count), "
                      "0) FROM public.streamer_donator_totals), "
                      "(SELECT count(*) || ':' || coalesce(sum(applied_reversed_paise), 0) FROM public.donation_reversals), "
                      "(SELECT count(*) FROM public.donation_accounting_evaluations), "
                      "(SELECT count(*) FROM public.payment_accounting_events))")
# SEC-08 item 2: rules.checked_amount's rule (positive, at most 2 decimals); amount_inr is numeric(12,2) already
AMOUNT_OK = "amount > 0 AND amount = round(amount, 2)"
AMOUNT_INR_OK = "amount_inr > 0"
RATE_CHECK ="NOT (p_{c} > 0 AND p_{c} < 'Infinity'::numeric)"  # NaN sorts above Infinity: refused too


def _lit(values) -> str:
    return "ARRAY[" + ", ".join(f"'{v}'" for v in values) + "]"


def _s(e: str) -> str:
    """The string at json `e`, or NULL when it is not a string (isinstance(v, str))."""
    return f"(CASE WHEN pg_catalog.json_typeof({e}) = 'string' THEN ({e}) #>> '{{}}' END)"


def _i(e: str) -> str:
    """The JSON integer token at `e` as numeric, or NULL: Python's isinstance(v, int) and not bool (5.0, 1e2: NULL;
    over razorpay.INT_DIGITS digits: NULL, as webhook_json reads it as a float)."""
    t = f"pg_catalog.btrim(({e})::text)"
    return f"(CASE WHEN pg_catalog.json_typeof({e}) = 'number' AND {t} ~ '^-?(0|[1-9][0-9]*)$' " \
           f"AND pg_catalog.length(pg_catalog.ltrim({t}, '-')) <= {INT_DIGITS} THEN {t}::numeric END)"


def _cases(events: dict) -> str:
    return " ".join(f"WHEN '{k}' THEN '{v}'" for k, v in events.items())


def _sibling(name: str) -> tuple[types.ModuleType, list[str]]:
    """An earlier migration module and the SQL its upgrade() executes, in order (the source of a restored body)."""
    (path,) = pathlib.Path(__file__).parent.glob(f"{name}_*.py")
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name}_for_0052", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements: list[str] = []
    module.op = types.SimpleNamespace(execute=lambda sql: statements.append(str(sql)))
    module.upgrade()
    return module, statements


def _replace_function(name: str, function: str) -> str:
    (sql,) = [s for s in _sibling(name)[1] if f"CREATE FUNCTION public.{function}(" in s]
    return sql.replace(f"CREATE FUNCTION public.{function}(", f"CREATE OR REPLACE FUNCTION public.{function}(", 1)


def _rates_0050() -> str:
    return _replace_function("0050", "exchange_rates_record")


def _rates_0052() -> str:
    sql = _rates_0050()
    for c in _sibling("0050")[0].CURRENCIES:
        old = f"p_{c} IS NULL OR p_{c} <= 0"
        assert sql.count(old) == 1, c
        sql = sql.replace(old, f"p_{c} IS NULL OR {RATE_CHECK.format(c=c)}")
    old = "a missing or non-positive rate"
    assert sql.count(old) == 1
    return sql.replace(old, "a missing, non-positive or non-finite rate")


def _signups_0051() -> str:
    return _replace_function("0051", "user_signups_runtime_unconfirmed")


SIGNUPS_0052 = """
    CREATE OR REPLACE FUNCTION public.user_signups_runtime_unconfirmed() RETURNS trigger LANGUAGE plpgsql
    SET search_path = pg_catalog, public AS $$
    BEGIN
        IF session_user NOT IN ('hyperchat_owner', 'hyperchat_migrator') THEN
            NEW.email_confirmed_at := NULL;  -- only the emailed link (an UPDATE) confirms an application
        END IF;
        RETURN NEW;
    END $$
"""


def upgrade() -> None:
    # ── retire the legacy upload_token_hash (owner 2026-11-30): nothing reads it (uploads authorize only through
    # app.security.upload_grant), so clear it before its CHECK. The credit writer re-derives every row's credit on
    # any UPDATE; this one changes no financial column, so the credits, the credit audit, the donor totals and the
    # accounting rows must come out identical, or 0052 stops and nothing changes. updated_at moves (the row changed).
    op.execute(f"""
        DO $$
        DECLARE cleared bigint; before text; after text;
        BEGIN
            SELECT {CREDIT_FINGERPRINT} INTO before;
            UPDATE public.donations SET upload_token_hash = NULL WHERE upload_token_hash IS NOT NULL;
            GET DIAGNOSTICS cleared = ROW_COUNT;
            SELECT {CREDIT_FINGERPRINT} INTO after;
            IF after IS DISTINCT FROM before THEN
                RAISE EXCEPTION '0052 stopped: clearing upload_token_hash would change credits or accounting '
                                '(nothing was changed)';
            END IF;
            RAISE NOTICE '0052: cleared the legacy upload_token_hash of % donation(s)', cleared;
        END $$
    """)

    # ── SEC-07: prove every existing row satisfies both CHECKs (ADD CONSTRAINT rescans them all) ──
    op.execute("""
        DO $$
        DECLARE bad_status bigint; bad_upload bigint;
        BEGIN
            SELECT count(*) FILTER (WHERE status_token_hash IS NOT NULL AND status_token_hash !~ '^[0-9a-f]{64}$'),
                   count(*) FILTER (WHERE upload_token_hash IS NOT NULL)
            INTO bad_status, bad_upload FROM public.donations;
            IF bad_status > 0 OR bad_upload > 0 THEN
                RAISE EXCEPTION '0052 stopped: % donation(s) with a malformed status_token_hash, % with an '
                                'upload_token_hash (nothing was changed)', bad_status, bad_upload;
            END IF;
        END $$
    """)
    op.execute("ALTER TABLE public.donations ADD CONSTRAINT donations_status_token_hash_format "
               "CHECK (status_token_hash IS NULL OR status_token_hash ~ '^[0-9a-f]{64}$')")
    op.execute("ALTER TABLE public.donations ADD CONSTRAINT donations_upload_token_hash_unused "
               "CHECK (upload_token_hash IS NULL)")

    # ── SEC-08 item 2: positive amounts in whole subunits (0032's reversal divides by (amount * 100)::bigint) ──
    op.execute(f"""
        DO $$
        DECLARE bad_amount bigint; bad_inr bigint;
        BEGIN
            SELECT count(*) FILTER (WHERE NOT ({AMOUNT_OK})), count(*) FILTER (WHERE NOT ({AMOUNT_INR_OK}))
            INTO bad_amount, bad_inr FROM public.donations;
            IF bad_amount > 0 OR bad_inr > 0 THEN
                RAISE EXCEPTION '0052 stopped: % donation(s) with an amount that is not positive in whole subunits, '
                                '% with a non-positive amount_inr (nothing was changed)', bad_amount, bad_inr;
            END IF;
        END $$
    """)
    op.execute(f"ALTER TABLE public.donations ADD CONSTRAINT donations_amount_positive CHECK ({AMOUNT_OK})")
    op.execute(f"ALTER TABLE public.donations ADD CONSTRAINT donations_amount_inr_positive CHECK ({AMOUNT_INR_OK})")

    # ── SEC-08 item 1: payout_accounts is history (D2: payouts out of scope), written only by the owner / ETL ──
    op.execute("REVOKE SELECT, INSERT, UPDATE, DELETE ON public.payout_accounts FROM hyperchat_app, hyperchat_worker")

    # ── evidence columns (NULL, unused until 0053) ──
    op.execute(f"""
        ALTER TABLE public.payment_webhook_events
            ADD COLUMN body_sha256 bytea CONSTRAINT payment_webhook_events_body_sha256_check
                CHECK (body_sha256 IS NULL OR length(body_sha256) = 32),
            ADD COLUMN signed_account text CONSTRAINT payment_webhook_events_signed_account_check
                CHECK (signed_account IN {ACCOUNTS})
    """)

    # ── SEC-01: the secrets and their audit ──
    op.execute(f"""
        CREATE TABLE public.payment_webhook_secrets (
            account text NOT NULL CHECK (account IN {ACCOUNTS}),
            slot text NOT NULL CHECK (slot IN ('current', 'next')),
            secret text NOT NULL CHECK (char_length(secret) BETWEEN 16 AND 512),
            environment text NOT NULL CHECK (environment IN ('test', 'live')),
            created_at timestamptz NOT NULL DEFAULT now(),
            created_by text NOT NULL CHECK (char_length(created_by) BETWEEN 1 AND 128),
            retired_at timestamptz,
            PRIMARY KEY (account, slot)
        )
    """)
    op.execute(f"""
        CREATE TABLE public.payment_security_events (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            kind text NOT NULL CHECK (kind IN {SECURITY_KINDS}),
            account text,
            slot text CHECK (slot IN ('current', 'next')),
            secret_sha256_prefix text CHECK (secret_sha256_prefix ~ '^[0-9a-f]{{8}}$'),
            operator text NOT NULL CHECK (char_length(operator) BETWEEN 1 AND 128),
            detail jsonb NOT NULL DEFAULT '{{}}'::jsonb,  -- an action code, never a value
            created_at timestamptz NOT NULL DEFAULT now()
        )
    """)
    for t in ("payment_security_events",):  # 0029's append-only guard, as on the evidence tables
        op.execute(f"CREATE TRIGGER {t}_guard BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.payment_evidence_guard()")
        op.execute(f"CREATE TRIGGER {t}_guard_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.payment_evidence_guard()")
    op.execute(f"""
        CREATE FUNCTION public.payment_webhook_secrets_audit() RETURNS trigger LANGUAGE plpgsql {SP} AS $$
        DECLARE
            v_operator text := pg_catalog.left(coalesce(NULLIF(pg_catalog.btrim(
                pg_catalog.current_setting('hyperchat.operator', true)), ''), session_user::text), 128);
            v_row public.payment_webhook_secrets;
            v_kind text; v_action text;
        BEGIN
            IF TG_OP = 'TRUNCATE' THEN
                INSERT INTO public.payment_security_events (kind, operator, detail)
                VALUES ('secret_retired', v_operator, pg_catalog.jsonb_build_object('action', 'truncated'));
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
                    v_operator, pg_catalog.jsonb_build_object('action', v_action));
            RETURN NULL;
        END $$
    """)
    op.execute("CREATE TRIGGER payment_webhook_secrets_audit AFTER INSERT OR UPDATE OR DELETE "
               "ON public.payment_webhook_secrets FOR EACH ROW EXECUTE FUNCTION public.payment_webhook_secrets_audit()")
    op.execute("CREATE TRIGGER payment_webhook_secrets_audit_truncate AFTER TRUNCATE "
               "ON public.payment_webhook_secrets FOR EACH STATEMENT "
               "EXECUTE FUNCTION public.payment_webhook_secrets_audit()")

    # ── the database verifier (called by nothing until the shadow comparison is switched on) ──
    op.execute(f"""
        CREATE FUNCTION public.razorpay_webhook_signer(p_raw bytea, p_signature text) RETURNS text[]
        LANGUAGE plpgsql STABLE SECURITY DEFINER {SP} AS $$
        DECLARE
            r record; v_digest bytea; v_rows integer := 0; v_matched text[] := '{{}}';
            -- razorpay.signature_matches: exactly 64 hex digits, either case; nothing is trimmed
            v_wellformed boolean := p_raw IS NOT NULL AND p_signature IS NOT NULL
                                    AND p_signature ~ '^[0-9a-fA-F]{{64}}$';
            v_presented bytea := pg_catalog.sha256(pg_catalog.convert_to(
                                     pg_catalog.lower(coalesce(p_signature, '')), 'UTF8'));
        BEGIN
            FOR r IN SELECT s.account, s.secret FROM public.payment_webhook_secrets s
                     WHERE s.retired_at IS NULL ORDER BY s.account, s.slot LOOP
                v_rows := v_rows + 1;
                -- every row's HMAC first, then the decision: the work does not depend on which row matches
                v_digest := pg_catalog.sha256(pg_catalog.convert_to(pg_catalog.encode(public.kyc_hmac_sha256(
                    pg_catalog.convert_to(r.secret, 'UTF8'), coalesce(p_raw, ''::bytea)), 'hex'), 'UTF8'));
                IF v_wellformed AND v_digest = v_presented AND NOT r.account = ANY (v_matched) THEN
                    v_matched := v_matched || r.account;
                END IF;
            END LOOP;
            IF v_rows = 0 THEN
                RETURN NULL;  -- no secret configured: the caller answers 503, never 401
            END IF;
            RETURN v_matched;
        END $$
    """)
    dispute, refund = "'" + "', '".join(DISPUTE_EVENTS) + "'", "'" + "', '".join(REFUND_EVENTS) + "'"
    ent, pay = "v_entity", "v_payment"
    op.execute(f"""
        CREATE FUNCTION public.razorpay_integrity_parse(p_raw bytea) RETURNS jsonb
        LANGUAGE plpgsql IMMUTABLE {SP} AS $$
        DECLARE
            b json; {ent} json; {pay} json; v_event text; v_kind text; v_implied text; v_allowed text[];
            v_given text; v_ref text; v_payment_id text; v_order text; v_phase text; v_currency text; v_reason text;
            v_amount numeric; v_deducted numeric; v_respond numeric; v_at numeric; v_complete boolean;
            v_pay_amount numeric; v_refunded numeric; v_snapshot numeric;
        BEGIN
            IF p_raw IS NULL THEN
                RETURN NULL;
            END IF;
            BEGIN  -- strict UTF-8 JSON, as the webhook route reads it; anything else is malformed (no evidence)
                b := pg_catalog.convert_from(p_raw, 'UTF8')::json;
                -- also valid as jsonb: no NUL and no unpaired surrogate in any string, every number in range
                -- (razorpay.webhook_json refuses the same bodies); b itself keeps each number's token text
                PERFORM b::jsonb;
            EXCEPTION WHEN data_exception OR program_limit_exceeded THEN
                RETURN NULL;
            END;
            IF pg_catalog.json_typeof(b) IS DISTINCT FROM 'object' THEN
                RETURN NULL;
            END IF;
            v_event := {_s("b -> 'event'")};
            IF v_event IN ({dispute}) THEN
                v_kind := 'dispute'; v_implied := CASE v_event {_cases(DISPUTE_EVENTS)} END;
                v_allowed := {_lit(DISPUTE_EVENTS.values())};
            ELSIF v_event IN ({refund}) THEN
                v_kind := 'refund'; v_implied := CASE v_event {_cases(REFUND_EVENTS)} END;
                v_allowed := {_lit(REFUND_EVENTS.values())};
            ELSE
                RETURN NULL;
            END IF;
            {ent} := b -> 'payload' -> v_kind -> 'entity';
            IF pg_catalog.json_typeof({ent}) IS DISTINCT FROM 'object' THEN
                RETURN NULL;
            END IF;
            v_ref := {_s(f"{ent} -> 'id'")};
            v_payment_id := {_s(f"{ent} -> 'payment_id'")};
            IF NOT coalesce(v_ref ~ CASE v_kind WHEN 'dispute' THEN '^disp_[A-Za-z0-9]{{1,40}}$'
                                                ELSE '^rfnd_[A-Za-z0-9]{{1,40}}$' END
                            AND v_payment_id ~ '^pay_[A-Za-z0-9]{{1,40}}$', false) THEN
                RETURN NULL;
            END IF;
            {pay} := b -> 'payload' -> 'payment' -> 'entity';
            v_order := {_s(f"{pay} -> 'order_id'")};
            IF NOT coalesce(v_order ~ '^order_[A-Za-z0-9]{{1,40}}$', false) THEN
                v_order := NULL;
            END IF;
            v_given := {_s(f"{ent} -> 'status'")};
            IF v_kind = 'dispute' THEN
                v_phase := {_s(f"{ent} -> 'phase'")};
                IF NOT coalesce(v_phase = ANY ({_lit(PHASES)}), false) THEN
                    v_phase := NULL;
                END IF;
            END IF;
            v_currency := {_s(f"{ent} -> 'currency'")};
            IF NOT coalesce(v_currency ~ '^[A-Z]{{3}}$', false) THEN
                v_currency := NULL;
            END IF;
            v_reason := {_s(f"{ent} -> 'reason_code'")};
            IF NOT coalesce(v_reason ~ '^[A-Za-z0-9_.:-]{{1,100}}$', false) THEN
                v_reason := NULL;
            END IF;
            v_amount := {_i(f"{ent} -> 'amount'")};
            IF v_amount < 0 THEN
                v_amount := NULL;
            END IF;
            IF v_kind = 'dispute' THEN
                v_deducted := {_i(f"{ent} -> 'amount_deducted'")};
                IF v_deducted < 0 THEN
                    v_deducted := NULL;
                END IF;
                v_respond := {_i(f"{ent} -> 'respond_by'")};
                IF NOT coalesce(v_respond > 0 AND v_respond < {EPOCH_MAX}, false) THEN
                    v_respond := NULL;
                END IF;
            END IF;
            v_at := {_i("b -> 'created_at'")};
            IF NOT coalesce(v_at > 0 AND v_at < {EPOCH_MAX}, false) THEN
                v_at := NULL;
            END IF;
            v_complete := coalesce(v_given = ANY (v_allowed), false) AND v_amount IS NOT NULL
                          AND v_currency IS NOT NULL AND (v_kind = 'refund' OR v_phase IS NOT NULL);
            -- integrity._refund_snapshot: the payment entity's amount_refunded, only for this evidence's payment
            IF pg_catalog.json_typeof({pay}) = 'object' AND {_s(f"{pay} -> 'id'")} = v_payment_id
               AND {_s(f"{pay} -> 'currency'")} = ANY ({_lit(SNAPSHOT_CURRENCIES)})
               AND {_s(f"{pay} -> 'currency'")} = v_currency THEN
                v_pay_amount := {_i(f"{pay} -> 'amount'")};
                v_refunded := {_i(f"{pay} -> 'amount_refunded'")};
                IF v_pay_amount > 0 AND v_refunded >= 0 AND v_refunded <= v_pay_amount THEN
                    v_snapshot := v_refunded;
                END IF;
            END IF;
            RETURN pg_catalog.jsonb_build_object(
                'kind', v_kind, 'event_type', v_event, 'provider_ref', v_ref, 'payment_id', v_payment_id,
                'order_id', v_order, 'phase', v_phase,
                'status', CASE WHEN v_given = ANY (v_allowed) THEN v_given ELSE v_implied END,
                'amount_paise', v_amount, 'currency', v_currency, 'amount_deducted_paise', v_deducted,
                'reason_code', v_reason, 'respond_by', v_respond, 'provider_event_at', v_at,
                'complete', v_complete, 'payment_amount_refunded_paise', v_snapshot);
        END $$
    """)

    # ── privileges: 0007's defaults gave app and worker DML (and the sequence) and readonly SELECT ──
    op.execute(f"REVOKE ALL ON public.payment_webhook_secrets FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON public.payment_security_events FROM {EVERYONE}")
    op.execute("REVOKE ALL ON SEQUENCE public.payment_security_events_id_seq FROM hyperchat_app, hyperchat_worker")
    op.execute("GRANT SELECT ON public.payment_security_events TO hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {SIGNER}, {PARSE}, {AUDIT}, {HMAC} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {SIGNER}, {PARSE} TO hyperchat_app")
    # rev2 §5.5 / register test 31: re-read what was just created and refuse unless owner and ACL are exactly these
    # (a later change to 0007's default privileges, or a role granted to another, would show up here)
    op.execute(f"""
        DO $$
        DECLARE r text; p text;
        BEGIN
            IF EXISTS (SELECT 1 FROM pg_catalog.pg_class WHERE oid IN ('public.payment_webhook_secrets'::regclass,
                           'public.payment_security_events'::regclass) AND relowner <> 'hyperchat_owner'::regrole)
               OR EXISTS (SELECT 1 FROM pg_catalog.pg_proc WHERE oid IN ('{SIGNER}'::regprocedure,
                              '{PARSE}'::regprocedure, '{AUDIT}'::regprocedure) AND proowner <> 'hyperchat_owner'::regrole)
            THEN
                RAISE EXCEPTION '0052 stopped: a new object is not owned by hyperchat_owner';
            END IF;
            FOREACH r IN ARRAY ARRAY['hyperchat_app', 'hyperchat_worker', 'hyperchat_auth', 'hyperchat_lifecycle',
                                     'hyperchat_stepup', 'hyperchat_readonly', 'public'] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES',
                                         'TRIGGER'] LOOP
                    IF has_table_privilege(r, 'public.payment_webhook_secrets', p)
                       OR has_table_privilege(r, 'public.payment_security_events', p)
                          <> (r = 'hyperchat_readonly' AND p = 'SELECT') THEN
                        RAISE EXCEPTION '0052 stopped: % has % on a new table beyond the design', r, p;
                    END IF;
                END LOOP;
                IF has_function_privilege(r, '{SIGNER}', 'EXECUTE') <> (r = 'hyperchat_app')
                   OR has_function_privilege(r, '{PARSE}', 'EXECUTE') <> (r = 'hyperchat_app')
                   OR has_function_privilege(r, '{AUDIT}', 'EXECUTE')
                   OR has_function_privilege(r, '{HMAC}', 'EXECUTE')
                   OR has_sequence_privilege(r, 'public.payment_security_events_id_seq', 'USAGE, SELECT, UPDATE')
                   OR has_schema_privilege(r, 'public', 'CREATE')
                   OR (r <> 'hyperchat_readonly' AND has_table_privilege(r, 'public.payout_accounts',
                                                                         'SELECT, INSERT, UPDATE, DELETE')) THEN
                    RAISE EXCEPTION '0052 stopped: % holds a function, sequence or schema right beyond the design', r;
                END IF;
            END LOOP;
        END $$
    """)

    # ── carried-over hardening ──
    op.execute(_rates_0052())
    op.execute(SIGNUPS_0052)


def downgrade() -> None:
    op.execute("""
        DO $$
        DECLARE secrets bigint; events bigint; filled bigint;
        BEGIN
            SELECT count(*) INTO secrets FROM public.payment_webhook_secrets;
            SELECT count(*) INTO events FROM public.payment_security_events;
            SELECT count(*) INTO filled FROM public.payment_webhook_events
            WHERE body_sha256 IS NOT NULL OR signed_account IS NOT NULL;
            IF secrets > 0 OR events > 0 OR filled > 0 THEN
                RAISE EXCEPTION 'downgrade of 0052 stopped: % webhook secret(s), % security event(s), % filled '
                                'evidence row(s) would be lost (nothing was changed)', secrets, events, filled;
            END IF;
        END $$
    """)
    op.execute(_signups_0051())
    op.execute(_rates_0050())
    op.execute(f"DROP FUNCTION {PARSE}")
    op.execute(f"DROP FUNCTION {SIGNER}")
    op.execute("DROP TABLE public.payment_webhook_secrets")
    op.execute(f"DROP FUNCTION {AUDIT}")
    op.execute("DROP TABLE public.payment_security_events")
    op.execute("ALTER TABLE public.payment_webhook_events DROP COLUMN signed_account, DROP COLUMN body_sha256")
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON public.payout_accounts TO hyperchat_app, hyperchat_worker")
    op.execute("ALTER TABLE public.donations DROP CONSTRAINT donations_amount_inr_positive, "
               "DROP CONSTRAINT donations_amount_positive")
    op.execute("ALTER TABLE public.donations DROP CONSTRAINT donations_upload_token_hash_unused, "
               "DROP CONSTRAINT donations_status_token_hash_format")
