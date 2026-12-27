"""The passkey for an agency's payee verification covers exactly what is recorded (owner 2026-12-22). Draft:
deployment needs its own go.

Revision ID: 9024 (placeholder; 0133 is allocated and is taken at the merge, after 0132)
Revises: 0124 (temporary)

* agency_verification_record: 0104's text with five changes (same signature, result columns, owner and ACL).
  1. 'verify' is approved for exactly the row it stores. The parameters are read back from the stored row: the action,
     the agency's country, the ten payee fields and the reason as stored (NULL where absent), and evidence_sha256, the
     SHA-256 of the evidence's canonical JSON (stepup_params_hash). Any other value, agency or administrator is refused.
     The evidence itself is not a parameter: the signed text is kept in stepup_challenges, and the API may not read
     evidence (0104). 'revoke' is approved the same way for {action, reason, evidence_sha256} and verification_id: the
     verification it ends, read under the locks. If another one was recorded since, the approval no longer matches.
  2. Both need a grant in every enforcement state: without one the answer is 'step_up_required' and nothing is left
     written, even if the caller commits. Earlier refusals keep their order and need no grant.
  3. It runs only at READ COMMITTED, as 0022, 0097 and 0101 do, so that what it reads after its locks is current. The
     API sets no level and so runs at the default.
  4. A long number (LONG_NUMBER) in a name, the address, the beneficiary reference, the reason or the evidence is a
     'bad_request', so that a full account number typed by mistake is not stored. The API asks the same before a passkey.
  5. A verification of an agency that was verified before, revoked since or not, writes one operator alert in the same
     transaction: both verifications' ids and the names of the fields that differ, never a value.
  0117's guard on verified_by refuses a recorded administrator who is not the one who gave the passkey, and
  stepup_authorize takes a grant only once, only in the transaction that consumed it.

* agency_payment_safeguards_missing: 0123's list without `payee_verification_bound` while this safeguard is complete:
  the text above is installed, 0117's trigger on the verifications is on, and every verification that counts today was
  approved for exactly its row. Otherwise, or when the answer is unknown, the entry is in the list. The other four
  entries stay, so agency payments stay closed. An agency whose verification does not count this way is verified again,
  or its verification is revoked.

No table, role, right or stored row changes. The downgrade restores the text of 0104 and of 0123.
"""

import hashlib
import importlib.util
import pathlib

from alembic import op

revision = "9024"
down_revision = "0124"
branch_labels = None
depends_on = None

_PATH = pathlib.Path(__file__).with_name("0104_agency_verification_activation.py")
_SPEC = importlib.util.spec_from_file_location("_hyperchat_0104_for_9024", _PATH)
_M = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_M)


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


# 9 digits in a row, or three groups of 3 to 6 with one space or hyphen between them; app.routers.agency_portal has the
# same two. A SHA-256 (of a document) is no number.
LONG_NUMBER = "[0-9]{9}|[0-9]{3,6}([ -][0-9]{3,6}){2}"
SHA256 = "[0-9A-Fa-f]{64}"
FREE_TEXT = ("legal_name", "organization_type", "registered_address", "beneficiary_ref")
ALERT_KIND = "agency_payee_changed"  # app.alerts.DB_ONLY_KINDS

NO_GRANT = "HC403"  # this function's own signal: undo the insert, then answer step_up_required
_REVOKE = f"""            PERFORM public.stepup_authorize('{_M.VERIFY_ACTION}', 'agency:' || g.id,
                jsonb_build_object('action', p_action), 'agency_payee_verifications.record');
            INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, reason)
            VALUES (g.id, p_evidence, p_actor, 'revoked', reason) RETURNING id INTO new_id;
            RETURN QUERY SELECT 'revoked'::text, new_id; RETURN;"""
_PARAMS = ",\n                   ".join(f"'{f}', r.{f}" for f in ("country_code", *_M.FIELDS, "reason"))

OLD_RECORD_SQL = _once(_M.RECORD_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
RECORD_SQL = _once(OLD_RECORD_SQL, "new_id uuid;",
                   "r public.agency_payee_verifications%ROWTYPE; current_id uuid;\n"
                   "            earlier public.agency_payee_verifications%ROWTYPE;")
RECORD_SQL = _once(RECORD_SQL, "           OR EXISTS (SELECT 1 FROM jsonb_each(f) e\n", f"""           OR regexp_replace(
                  concat_ws(E'\\n', {', '.join(f"f ->> '{k}'" for k in FREE_TEXT)}, reason, p_evidence::text),
                  '{SHA256}', '', 'g') ~ '{LONG_NUMBER}'
           OR EXISTS (SELECT 1 FROM jsonb_each(f) e
""")
RECORD_SQL = _once(RECORD_SQL, """    BEGIN
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor""", """    BEGIN
        -- what is read after the locks must be what was committed before they were granted
        IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
            RAISE EXCEPTION 'agency_verification_record needs READ COMMITTED'
                USING ERRCODE = 'invalid_transaction_state';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM public.users WHERE id = p_actor""")
RECORD_SQL = _once(RECORD_SQL, _REVOKE, f"""            -- agency_verified's own choice: the newest event, which the check above found to be a verification
            SELECT x.id INTO current_id FROM public.agency_payee_verifications x
            WHERE x.agency_id = g.id ORDER BY x.verified_at DESC, x.id DESC LIMIT 1;
            BEGIN
                INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, reason)
                VALUES (g.id, p_evidence, p_actor, 'revoked', reason) RETURNING * INTO r;
                IF public.stepup_authorize('{_M.VERIFY_ACTION}', 'agency:' || g.id, jsonb_build_object('action', p_action,
                       'reason', r.reason, 'evidence_sha256', public.stepup_params_hash(r.evidence),
                       'verification_id', current_id), 'agency_payee_verifications.record') IS NULL THEN
                    RAISE EXCEPTION 'a revocation needs its own passkey approval' USING ERRCODE = '{NO_GRANT}';
                END IF;
            EXCEPTION WHEN SQLSTATE '{NO_GRANT}' THEN
                RETURN QUERY SELECT 'step_up_required'::text, NULL::uuid; RETURN;
            END;
            RETURN QUERY SELECT 'revoked'::text, r.id; RETURN;""")
RECORD_SQL = _once(RECORD_SQL, """            RETURNING id INTO new_id;
        EXCEPTION WHEN check_violation""", f"""            RETURNING * INTO r;
            -- approved for exactly the row just stored; without a grant the block below undoes it
            IF public.stepup_authorize('{_M.VERIFY_ACTION}', 'agency:' || g.id, jsonb_build_object('action', p_action,
                   {_PARAMS},
                   'evidence_sha256', public.stepup_params_hash(r.evidence)),
                   'agency_payee_verifications.record') IS NULL THEN
                RAISE EXCEPTION 'a payee verification needs its own passkey approval' USING ERRCODE = '{NO_GRANT}';
            END IF;
        EXCEPTION WHEN SQLSTATE '{NO_GRANT}' THEN
            RETURN QUERY SELECT 'step_up_required'::text, NULL::uuid; RETURN;
        WHEN check_violation""")
RECORD_SQL = _once(RECORD_SQL, f"""        PERFORM public.stepup_authorize('{_M.VERIFY_ACTION}', 'agency:' || g.id,
            jsonb_build_object('action', p_action), 'agency_payee_verifications.record');
        RETURN QUERY SELECT 'verified'::text, new_id;""", f"""        -- the last details that were verified, also when they were revoked since
        SELECT x.* INTO earlier FROM public.agency_payee_verifications x
        WHERE x.agency_id = g.id AND x.action = 'verified' AND x.id <> r.id
        ORDER BY x.verified_at DESC, x.id DESC LIMIT 1;
        IF FOUND THEN
            INSERT INTO public.system_alerts (source, severity, message, context)
            VALUES ('admin', 'error', '{ALERT_KIND}', jsonb_build_object('kind', '{ALERT_KIND}', 'agency_id', g.id,
                'verification_id', r.id, 'previous_verification_id', earlier.id, 'changed', COALESCE((
                    SELECT string_agg(n.key, ',' ORDER BY n.key COLLATE "C") FROM jsonb_each(to_jsonb(r)) n
                    WHERE n.key IN ({_M._Q(("country_code", *_M.FIELDS))})
                      AND n.value IS DISTINCT FROM to_jsonb(earlier) -> n.key), 'none')));
        END IF;
        RETURN QUERY SELECT 'verified'::text, r.id;""")


LIST = "public.agency_payment_safeguards_missing()"
ENTRY = "payee_verification_bound"
_BODY = RECORD_SQL[RECORD_SQL.index("$$") + 2:RECORD_SQL.rindex("$$")]
RECORD_MD5 = hashlib.md5(_BODY.encode()).hexdigest()

# r: the verification that counts today, g: its agency. True only if its passkey approved exactly this row. The
# canonical form allows no more than four levels: a deeper value is no proof.
PROVEN = f"""CASE WHEN jsonb_path_exists(r.evidence, 'strict $.**{{5 to last}}') IS NOT FALSE THEN false ELSE EXISTS (
                SELECT 1 FROM public.stepup_actor_records a JOIN public.stepup_grants s ON s.id = a.grant_id
                WHERE a.source_table = 'agency_payee_verifications' AND a.source_id = r.id::text
                  AND a.actor_user_id = r.verified_by AND s.user_id = r.verified_by
                  AND s.action = '{_M.VERIFY_ACTION}' AND s.target = 'agency:' || g.id
                  AND s.claimed_at IS NOT NULL AND s.claimed_anchor = 'agency_payee_verifications.record'
                  AND s.params_hash = public.stepup_params_hash(jsonb_build_object('action', 'verify',
                   {_PARAMS},
                   'evidence_sha256', public.stepup_params_hash(r.evidence)))) END"""
# IS NOT TRUE, never NOT: an unknown answer is a missing proof
UNPROVEN = f"""FROM public.agencies g
            CROSS JOIN LATERAL (SELECT x.* FROM public.agency_payee_verifications x WHERE x.agency_id = g.id
                                ORDER BY x.verified_at DESC, x.id DESC LIMIT 1) r
            WHERE public.agency_verified(g.id) AND ({PROVEN}) IS NOT TRUE"""

# The entry leaves the list only while everything is there; an unknown answer keeps it.
# 0123's text, written out: loading 0123 loads its whole chain, for every migration that loads this one. A test compares.
OLD_LIST_SQL = f"""
    CREATE OR REPLACE FUNCTION {LIST} RETURNS text[] LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT ARRAY['payee_verification_bound', 'voided_payment_kept', 'payment_evidence', 'check_before_transfer',
                     'refund_dispute_reconciliation']::text[]
    $$
"""
LIST_SQL = _once(OLD_LIST_SQL, f"SELECT ARRAY['{ENTRY}', ", f"""SELECT CASE WHEN
            (SELECT md5(p.prosrc) FROM pg_proc p WHERE p.oid = to_regprocedure('{_M.RECORD}')) = '{RECORD_MD5}'
            AND (SELECT count(*) = 1 FROM pg_trigger t WHERE t.tgname = 'stepup_actor_guard'
                 AND t.tgrelid = 'public.agency_payee_verifications'::regclass AND t.tgenabled IN ('O', 'A'))
            AND NOT EXISTS (SELECT 1 {UNPROVEN})
        THEN '{{}}'::text[] ELSE ARRAY['{ENTRY}'] END
        || ARRAY[""")


def upgrade() -> None:
    op.execute(RECORD_SQL)
    op.execute(LIST_SQL)


def downgrade() -> None:
    op.execute(OLD_LIST_SQL)
    op.execute(OLD_RECORD_SQL)
