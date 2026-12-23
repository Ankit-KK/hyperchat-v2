"""The passkey for an agency's payee verification covers exactly what is recorded (SR-C1-1, owner 2026-12-22). Draft:
deployment needs its own go.

Revision ID: 9024 (placeholder; 0133 is allocated and is taken at the merge, after 0132)
Revises: 0122 (temporary)

Until now the approval covered the word "verify" and the agency only (0104), so an approval given for one payee also
let another be recorded; and while step-up is in draft no approval was needed at all.

* agency_verification_record: 0104's text with three changes (same signature, result columns, owner and ACL).
  1. 'verify' is approved for exactly the row it stores. The parameters are read back from the stored row: the action,
     the agency's country, the ten payee fields and the reason as stored (NULL where absent), and evidence_sha256, the
     SHA-256 of the evidence's canonical JSON (stepup_params_hash). Any other value, agency or administrator is refused.
     The evidence itself is not a parameter: the signed text is kept in stepup_challenges, and the API may not read
     evidence (0104). 'revoke' is approved the same way for {action, reason, evidence_sha256} and verification_id: the
     verification it ends, read under the locks. If another one was recorded since, the approval no longer matches.
  2. Both need a grant in every enforcement state: without one the answer is 'step_up_required' and nothing is left
     written, even if the caller commits. Earlier refusals keep their order and need no grant.
  3. It runs only at READ COMMITTED, as 0022, 0097 and 0101 do (SR-445-F1). It locks the agency and then reads its
     newest verification. In a transaction that began at a stricter level that read is as old as the transaction, so an
     approval could end a verification recorded after it. The API sets no level and so runs at the default.
  0117's guard on verified_by refuses a recorded administrator who is not the one who gave the passkey, and
  stepup_authorize takes a grant only once, only in the transaction that consumed it.

No table, role, right or stored row changes. The downgrade restores 0104's text and so reopens the gap.
"""

import importlib.util
import pathlib

from alembic import op

revision = "9024"
down_revision = "0122"
branch_labels = None
depends_on = None

_PATH = pathlib.Path(__file__).with_name("0104_agency_verification_activation.py")
_SPEC = importlib.util.spec_from_file_location("_hyperchat_0104_for_9024", _PATH)
_M = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_M)


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, old
    return sql.replace(old, new)


NO_GRANT = "HC403"  # this function's own signal: undo the insert, then answer step_up_required
_REVOKE = f"""            PERFORM public.stepup_authorize('{_M.VERIFY_ACTION}', 'agency:' || g.id,
                jsonb_build_object('action', p_action), 'agency_payee_verifications.record');
            INSERT INTO public.agency_payee_verifications (agency_id, evidence, verified_by, action, reason)
            VALUES (g.id, p_evidence, p_actor, 'revoked', reason) RETURNING id INTO new_id;
            RETURN QUERY SELECT 'revoked'::text, new_id; RETURN;"""
_PARAMS = ",\n                   ".join(f"'{f}', r.{f}" for f in ("country_code", *_M.FIELDS, "reason"))

OLD_RECORD_SQL = _once(_M.RECORD_SQL, "CREATE FUNCTION", "CREATE OR REPLACE FUNCTION")
RECORD_SQL = _once(OLD_RECORD_SQL, "new_id uuid;",
                   "r public.agency_payee_verifications%ROWTYPE; current_id uuid;")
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
        RETURN QUERY SELECT 'verified'::text, new_id;""", "        RETURN QUERY SELECT 'verified'::text, r.id;")


def upgrade() -> None:
    op.execute(RECORD_SQL)


def downgrade() -> None:
    op.execute(OLD_RECORD_SQL)
