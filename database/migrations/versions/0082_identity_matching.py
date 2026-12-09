"""PAN identity matching, prepared and disabled (owner OD-P9 2026-12-05; owner 2026-12-08: "If an approved creator's
verified identity matches another existing creator, hold the case for manual owner review. Do not automatically
suspend, merge or modify either account.").

Revision ID: 0082
Revises: 0081

Nothing here is switched on and no PAN is processed: the policy row ships disabled, without a key id and without a
reviewer. Didit's PAN field and its format are not confirmed by a real result (a gate before enabling, docs/kyc.md).

* The key never reaches the database. The API computes HMAC-SHA256(key, "hyperchat/pan-identity/v1:" + PAN), the PAN
  trimmed, upper-cased and of the strict form AAAAA9999A, only after the database accepted a signed approval
  webhook, and hands the database the hex digest. Neither the PAN nor the digest is logged, alerted, or returned.
* kyc_identity_matching_policy  OWNER ONLY, one row: enabled, key_id (the key's label; a new key means the old
  fingerprints stop matching, so the verdict is 'unavailable' until re-verification or the controlled backfill) and
  reviewer_user_id (the one account that may resolve a case). Shipped: disabled, NULLs.
* kyc_identity_fingerprints  CLOSED to every runtime role, readonly too; append-only. One per KYC session: the user,
  the key id, the digest.
* kyc_identity_match_cases  append-only, never the digest: a user pair (least, greatest) and the two fingerprints
  that matched (UNIQUE). One open case per pair.
* kyc_identity_match_resolutions  append-only: one per case, same_person | different_people, the reason, the
  reviewer (the step-up grant's user) and the grant; dated by clock_timestamp() after the lock.
* kyc_identity_fingerprint_record(session, key_id, digest) (hyperchat_app): records only while enabled with that key
  id, for the user's current approved PAN-verified session, then calls the case step below, on 'recorded' and on
  'kept' alike. Nothing else changes: no status, affiliation, page, payout, KYC, login, rate or commission. Results
  are text; the digest is checked here, so no constraint error ever prints it.
* kyc_identity_match_cases_open(user) OWNER ONLY (the record function and F2): under one advisory lock, opens a case
  for every other creator owner sharing a digest under the current key, unless the pair is settled for that PAN: an
  open case, a same_person decision, or a decision on a case whose fingerprints carry the same digest under the same
  key (the same PAN seen again, by a re-verification or an older fingerprint, is no new evidence; a different shared
  PAN or a new key is). Idempotent; returns how many cases it opened. A user without a creator page gets none yet.
* kyc_identity_match_resolve(case, decision, reason) (hyperchat_app): the reviewer only, with the step-up grant
  kyc.identity_match.resolve on identity-match-case:{id} required even while enforcement is draft; records the
  decision and nothing else (any change to an account uses the existing admin actions).
* kyc_identity_match_cases_list() (hyperchat_app, admin routes): the cases without any digest.
* agency_identity_verdict(signup) OWNER ONLY, for the G7 activation (F2), from the fingerprints live:
  'unavailable' (disabled, no key id, no fingerprint of the creator under the key, or any other KYC-approved current
  creator owner without one: 'none' never means "never looked"), 'match' (a pair resolved same_person),
  'ambiguous' (any other matching fingerprint whose pair has no different_people decision for that digest under
  that key), else 'none'. F2 calls kyc_identity_match_cases_open first, in the same transaction (its lock is held
  to commit, so no fingerprint lands between the verdict and the activation), refuses activation on anything but
  'none', writes nothing else, and commits the opened cases even when it refuses (docs/agency-program.md).

The step-up action CHECK gains kyc.identity_match.resolve (0080's pattern); no existing definer is redrawn. Downgrade
refuses while any fingerprint, case or resolution exists or the policy differs from its seed.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0082"
down_revision = "0081"
branch_labels = None
depends_on = None

DEFINER = "SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp"
OWNER_FN = "SET search_path = pg_catalog, public, pg_temp"


def _load(name: str):
    path = pathlib.Path(__file__).with_name(name)
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{name[:4]}_for_0082", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain."""
    here = pathlib.Path(__file__)
    for path in sorted(here.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] >= revision[:4] or "ACTIONS = " not in path.read_text(encoding="utf-8"):
            continue
        return _load(path.name).ACTIONS
    raise RuntimeError("no earlier step-up action list")


RUNTIME = _load("0080_agency_suspension_holds.py").RUNTIME
EVERYONE = ", ".join((*RUNTIME, "PUBLIC"))
OLD_ACTIONS = _previous_actions()
RESOLVE_ACTION = "kyc.identity_match.resolve"
ACTIONS = OLD_ACTIONS + (RESOLVE_ACTION,)  # app.stepup.canonical.ACTIONS
LOCK = "pg_advisory_xact_lock(1768189283, 0)"  # ASCII 'idmc': fingerprints, cases, resolutions; no other user
POLICY, PRINTS, CASES, RESOLUTIONS = ("kyc_identity_matching_policy", "kyc_identity_fingerprints",
                                      "kyc_identity_match_cases", "kyc_identity_match_resolutions")
TABLES = (POLICY, PRINTS, CASES, RESOLUTIONS)
APPEND_ONLY = (PRINTS, CASES, RESOLUTIONS)
RECORD = "public.kyc_identity_fingerprint_record(uuid, text, text)"
RESOLVE = "public.kyc_identity_match_resolve(uuid, text, text)"
LIST = "public.kyc_identity_match_cases_list()"
VERDICT = "public.agency_identity_verdict(uuid)"
OPEN = "public.kyc_identity_match_cases_open(uuid)"
APP_FUNCTIONS = (RECORD, RESOLVE, LIST)
OWNER_ONLY_FUNCTIONS = (OPEN, VERDICT)
_Q = lambda xs: ", ".join(f"'{x}'" for x in xs)  # noqa: E731

TABLES_SQL = f"""
    CREATE TABLE public.{POLICY} (
        id boolean PRIMARY KEY DEFAULT true CHECK (id),
        enabled boolean NOT NULL DEFAULT false,
        key_id text CHECK (key_id ~ '^[a-z0-9_-]{{1,32}}$'),
        reviewer_user_id uuid,  -- no FK: a deleted account stays named (and nobody resolves)
        changed_at timestamptz NOT NULL DEFAULT now(),
        change_note text NOT NULL DEFAULT '0082 seed: disabled (OD-P9 gates)',
        CHECK (NOT enabled OR key_id IS NOT NULL)
    );
    INSERT INTO public.{POLICY} DEFAULT VALUES;
    CREATE TABLE public.{PRINTS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        kyc_session_id uuid NOT NULL UNIQUE REFERENCES public.kyc_sessions(id) ON DELETE RESTRICT,
        key_id text NOT NULL,
        digest text NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX {PRINTS}_digest_idx ON public.{PRINTS} (key_id, digest);
    CREATE INDEX {PRINTS}_user_idx ON public.{PRINTS} (user_id, key_id);
    CREATE TABLE public.{CASES} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_low uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        user_high uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
        fingerprint_low uuid NOT NULL REFERENCES public.{PRINTS}(id) ON DELETE RESTRICT,
        fingerprint_high uuid NOT NULL REFERENCES public.{PRINTS}(id) ON DELETE RESTRICT,
        opened_at timestamptz NOT NULL DEFAULT now(),
        CHECK (user_low < user_high),
        UNIQUE (fingerprint_low, fingerprint_high)
    );
    CREATE INDEX {CASES}_pair_idx ON public.{CASES} (user_low, user_high);
    CREATE TABLE public.{RESOLUTIONS} (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        case_id uuid NOT NULL UNIQUE REFERENCES public.{CASES}(id) ON DELETE RESTRICT,
        decision text NOT NULL CHECK (decision IN ('same_person', 'different_people')),
        reason text NOT NULL CHECK (char_length(reason) BETWEEN 10 AND 500),
        reviewer_user_id uuid NOT NULL,  -- the step-up grant's user (no FK: the audit keeps the identity)
        grant_id uuid NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now()
    )
"""

# A pair is settled for a shared PAN (key id + digest) when it has an open case, a same_person decision, or a decision
# on a case whose fingerprints carry that same digest under that key: the same PAN seen again is no new evidence.
_SETTLED = f"""
    EXISTS (SELECT 1 FROM public.{CASES} k JOIN public.{PRINTS} kf ON kf.id = k.fingerprint_low
            LEFT JOIN public.{RESOLUTIONS} r ON r.case_id = k.id
            WHERE k.user_low = {{lo}} AND k.user_high = {{hi}}
              AND (r.id IS NULL OR r.decision = 'same_person'
                   OR (kf.key_id, kf.digest) = ({{key}}, {{digest}})))"""

OPEN_SQL = f"""
    CREATE FUNCTION {OPEN.replace("(uuid)", "(p_user uuid)")} RETURNS integer
    LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE pol public.{POLICY}%ROWTYPE; o record; lo uuid; hi uuid; n integer := 0;
    BEGIN
        PERFORM {LOCK};  -- held to the caller's commit: F2 reads the verdict and activates under it
        SELECT * INTO pol FROM public.{POLICY};
        IF p_user IS NULL OR NOT COALESCE(pol.enabled, false) OR pol.key_id IS NULL
           OR NOT EXISTS (SELECT 1 FROM public.streamers WHERE user_id = p_user) THEN
            RETURN 0;  -- no creator of their own: nothing to review yet (a later call opens it)
        END IF;
        FOR o IN SELECT DISTINCT ON (b.user_id, a.digest) b.user_id, a.id AS mine, b.id AS theirs, a.digest
                 FROM public.{PRINTS} a JOIN public.{PRINTS} b
                   ON b.key_id = a.key_id AND b.digest = a.digest AND b.user_id <> a.user_id
                 WHERE a.user_id = p_user AND a.key_id = pol.key_id
                   AND EXISTS (SELECT 1 FROM public.streamers x WHERE x.user_id = b.user_id)
                 ORDER BY b.user_id, a.digest, a.created_at DESC, b.created_at DESC
        LOOP
            lo := LEAST(p_user, o.user_id); hi := GREATEST(p_user, o.user_id);
            IF NOT {_SETTLED.format(lo='lo', hi='hi', key='pol.key_id', digest='o.digest')} THEN
                INSERT INTO public.{CASES} (user_low, user_high, fingerprint_low, fingerprint_high, opened_at)
                VALUES (lo, hi, CASE WHEN lo = p_user THEN o.mine ELSE o.theirs END,
                        CASE WHEN lo = p_user THEN o.theirs ELSE o.mine END, clock_timestamp());
                n := n + 1;
            END IF;
        END LOOP;
        RETURN n;
    END $$
"""

RECORD_SQL = f"""
    CREATE FUNCTION {RECORD.replace("(uuid, text, text)", "(p_session uuid, p_key_id text, p_digest text)")}
    RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE pol public.{POLICY}%ROWTYPE; s public.kyc_sessions%ROWTYPE;
    BEGIN
        IF p_session IS NULL OR COALESCE(p_digest, '') !~ '^[0-9a-f]{{64}}$' THEN
            RETURN 'bad_request';
        END IF;
        SELECT * INTO pol FROM public.{POLICY};
        IF NOT COALESCE(pol.enabled, false) OR pol.key_id IS DISTINCT FROM p_key_id THEN
            RETURN 'disabled';
        END IF;
        SELECT * INTO s FROM public.kyc_sessions WHERE session_id = p_session;
        IF NOT FOUND THEN
            RETURN 'unknown_session';
        END IF;
        -- the user's current approval, PAN-verified (0041), as recorded from a signed webhook
        IF NOT EXISTS (SELECT 1 FROM public.kyc_effective(s.user_id, s.environment) e
                       WHERE e.approved AND e.session_id = s.session_id)
           OR NOT public.kyc_documents_pan(s.check_statuses) THEN
            RETURN 'not_pan_approved';
        END IF;
        PERFORM {LOCK};
        IF EXISTS (SELECT 1 FROM public.{PRINTS} f WHERE f.kyc_session_id = s.id) THEN
            PERFORM {OPEN.replace("(uuid)", "")}(s.user_id);  -- idempotent: a creator page added since opens its case
            RETURN 'kept';
        END IF;
        INSERT INTO public.{PRINTS} (user_id, kyc_session_id, key_id, digest, created_at)
        VALUES (s.user_id, s.id, p_key_id, p_digest, clock_timestamp());
        PERFORM {OPEN.replace("(uuid)", "")}(s.user_id);
        RETURN 'recorded';
    END $$
"""

RESOLVE_SQL = f"""
    CREATE FUNCTION {RESOLVE.replace("(uuid, text, text)", "(p_case uuid, p_decision text, p_reason text)")}
    RETURNS text LANGUAGE plpgsql {DEFINER} AS $$
    DECLARE v_reason text := btrim(p_reason); v_reviewer uuid; v_grant uuid; v_actor uuid;
    BEGIN
        IF p_case IS NULL OR p_decision IS NULL OR p_decision NOT IN ('same_person', 'different_people') THEN
            RETURN 'bad_request';
        ELSIF v_reason IS NULL OR char_length(v_reason) NOT BETWEEN 10 AND 500 THEN
            RETURN 'reason_required';
        END IF;
        PERFORM {LOCK};
        IF NOT EXISTS (SELECT 1 FROM public.{CASES} WHERE id = p_case) THEN
            RETURN 'not_found';
        ELSIF EXISTS (SELECT 1 FROM public.{RESOLUTIONS} WHERE case_id = p_case) THEN
            RETURN 'not_open';
        END IF;
        SELECT reviewer_user_id INTO v_reviewer FROM public.{POLICY};
        IF v_reviewer IS NULL THEN
            RETURN 'reviewer_unset';  -- the owner has not named the reviewing account
        ELSIF NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = v_reviewer AND u.is_active AND u.role = 'admin')
        THEN
            RETURN 'reviewer_inactive';
        END IF;
        -- a grant is required whatever stepup_enforcement says (0090's rule): NULL is a refusal here
        v_grant := public.stepup_authorize('{RESOLVE_ACTION}', 'identity-match-case:' || p_case,
                                           jsonb_build_object('decision', p_decision), '{RESOLUTIONS}.resolve');
        IF v_grant IS NULL THEN
            RETURN 'step_up_required';
        END IF;
        SELECT g.user_id INTO v_actor FROM public.stepup_grants g WHERE g.id = v_grant;
        IF v_actor IS DISTINCT FROM v_reviewer THEN
            RETURN 'not_reviewer';  -- the caller rolls back: the grant stays unspent
        END IF;
        INSERT INTO public.{RESOLUTIONS} (case_id, decision, reason, reviewer_user_id, grant_id, created_at)
        VALUES (p_case, p_decision, v_reason, v_actor, v_grant, clock_timestamp());
        RETURN 'resolved';
    END $$
"""

LIST_SQL = f"""
    CREATE FUNCTION {LIST}
    RETURNS TABLE (case_id uuid, opened_at timestamptz, user_low uuid, email_low text, creators_low text[],
                   user_high uuid, email_high text, creators_high text[], decision text, reason text,
                   reviewer_user_id uuid, resolved_at timestamptz)
    LANGUAGE sql STABLE {DEFINER} AS $$
        SELECT k.id, k.opened_at,
               k.user_low, ul.email, ARRAY(SELECT x.streamer_slug FROM public.streamers x WHERE x.user_id = k.user_low
                                           ORDER BY x.streamer_slug),
               k.user_high, uh.email, ARRAY(SELECT x.streamer_slug FROM public.streamers x WHERE x.user_id = k.user_high
                                            ORDER BY x.streamer_slug),
               r.decision, r.reason, r.reviewer_user_id, r.created_at
        FROM public.{CASES} k
        JOIN public.users ul ON ul.id = k.user_low
        JOIN public.users uh ON uh.id = k.user_high
        LEFT JOIN public.{RESOLUTIONS} r ON r.case_id = k.id
        ORDER BY r.id IS NOT NULL, k.opened_at, k.id
    $$
"""

VERDICT_SQL = f"""
    CREATE FUNCTION {VERDICT.replace("(uuid)", "(p_signup uuid)")} RETURNS text
    LANGUAGE plpgsql STABLE {DEFINER} AS $$
    DECLARE pol public.{POLICY}%ROWTYPE; u uuid; m record; ambiguous boolean := false;
    BEGIN
        SELECT * INTO pol FROM public.{POLICY};
        IF NOT COALESCE(pol.enabled, false) OR pol.key_id IS NULL THEN
            RETURN 'unavailable';
        END IF;
        SELECT x.user_id INTO u FROM public.user_signups a JOIN public.streamers x ON x.id = a.streamer_id
        WHERE a.id = p_signup;
        IF u IS NULL OR NOT EXISTS (SELECT 1 FROM public.{PRINTS} f WHERE f.user_id = u AND f.key_id = pol.key_id) THEN
            RETURN 'unavailable';
        END IF;
        -- coverage: 'none' only when every other KYC-approved creator owner was fingerprinted under this key
        IF EXISTS (SELECT 1 FROM (SELECT DISTINCT x.user_id FROM public.streamers x WHERE x.user_id IS NOT NULL
                                  AND x.user_id <> u) o
                   WHERE EXISTS (SELECT 1 FROM public.kyc_provider_config c
                                 WHERE public.user_kyc_approved(o.user_id, c.environment))
                     AND NOT EXISTS (SELECT 1 FROM public.{PRINTS} f WHERE f.user_id = o.user_id
                                     AND f.key_id = pol.key_id)) THEN
            RETURN 'unavailable';
        END IF;
        FOR m IN SELECT DISTINCT LEAST(a.user_id, b.user_id) AS lo, GREATEST(a.user_id, b.user_id) AS hi, a.digest
                 FROM public.{PRINTS} a JOIN public.{PRINTS} b
                   ON b.key_id = a.key_id AND b.digest = a.digest AND b.user_id <> a.user_id
                 WHERE a.user_id = u AND a.key_id = pol.key_id
        LOOP
            IF EXISTS (SELECT 1 FROM public.{CASES} k JOIN public.{RESOLUTIONS} r ON r.case_id = k.id
                       WHERE k.user_low = m.lo AND k.user_high = m.hi AND r.decision = 'same_person') THEN
                RETURN 'match';
            ELSIF NOT EXISTS (SELECT 1 FROM public.{CASES} k JOIN public.{RESOLUTIONS} r ON r.case_id = k.id
                              JOIN public.{PRINTS} kf ON kf.id = k.fingerprint_low
                              WHERE k.user_low = m.lo AND k.user_high = m.hi AND r.decision = 'different_people'
                                AND kf.key_id = pol.key_id AND kf.digest = m.digest) THEN
                ambiguous := true;  -- an open case, or a match without a case yet (F2 opens it first)
            END IF;
        END LOOP;
        RETURN CASE WHEN ambiguous THEN 'ambiguous' ELSE 'none' END;
    END $$
"""

# After the grants: no table privilege for any runtime role (the policy and fingerprints are closed; cases and
# resolutions are read through the list definer, which never returns a digest); EXECUTE on the three app functions
# for app only; the verdict for no runtime role.
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE g text; p text; t text; f text; bad text[] := '{{}}';
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_Q(RUNTIME)}, 'public'] LOOP
            FOREACH t IN ARRAY ARRAY[{_Q(TABLES)}] LOOP
                FOREACH p IN ARRAY ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', 'TRIGGER'] LOOP
                    IF has_table_privilege(g, 'public.' || t, p) THEN
                        bad := bad || format('%s %s on %s', g, p, t);
                    END IF;
                END LOOP;
            END LOOP;
            FOREACH f IN ARRAY ARRAY[{_Q(APP_FUNCTIONS + OWNER_ONLY_FUNCTIONS)}] LOOP
                IF has_function_privilege(g, f, 'EXECUTE') <> (g = 'hyperchat_app' AND f IN ({_Q(APP_FUNCTIONS)})) THEN
                    bad := bad || format('%s EXECUTE %s', g, f);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0082 stopped: unexpected privileges: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def _action_check(actions) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute(f"ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check "
               f"CHECK (action IN ({_Q(actions)}))")


def upgrade() -> None:
    op.execute(TABLES_SQL)
    for t in APPEND_ONLY:  # append-only for every role, the owner too (0067's guard)
        op.execute(f"CREATE TRIGGER {t}_append_only BEFORE UPDATE OR DELETE ON public.{t} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {t}_append_only_truncate BEFORE TRUNCATE ON public.{t} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    for sql in (OPEN_SQL, RECORD_SQL, RESOLVE_SQL, LIST_SQL, VERDICT_SQL):
        op.execute(sql)
    _action_check(ACTIONS)
    op.execute(f"REVOKE ALL ON {', '.join('public.' + t for t in TABLES)} FROM {EVERYONE}")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(APP_FUNCTIONS + OWNER_ONLY_FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(APP_FUNCTIONS)} TO hyperchat_app")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        DECLARE n bigint; pol public.{POLICY}%ROWTYPE;
        BEGIN
            SELECT (SELECT count(*) FROM public.{PRINTS}) + (SELECT count(*) FROM public.{CASES})
                 + (SELECT count(*) FROM public.{RESOLUTIONS}) INTO n;
            SELECT * INTO pol FROM public.{POLICY};
            IF n > 0 OR pol.enabled OR pol.key_id IS NOT NULL OR pol.reviewer_user_id IS NOT NULL THEN
                RAISE EXCEPTION 'downgrade of 0082 stopped: % fingerprint, case or resolution row(s), or the policy '
                                'is not its seed (nothing was changed); the operational rollback is a restore', n;
            END IF;
            IF EXISTS (SELECT 1 FROM public.stepup_challenges WHERE action = '{RESOLVE_ACTION}') THEN
                RAISE EXCEPTION 'downgrade of 0082 stopped: step-up challenges for {RESOLVE_ACTION} exist';
            END IF;
        END $$
    """)
    _action_check(OLD_ACTIONS)
    op.execute(f"DROP FUNCTION {VERDICT}, {LIST}, {RESOLVE}, {RECORD}, {OPEN}")
    for t in (RESOLUTIONS, CASES, PRINTS, POLICY):
        op.execute(f"DROP TABLE public.{t}")
