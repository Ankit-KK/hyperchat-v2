"""An administrator releases commission that is held only because the partnership ended normally after checkout
(Q-68, Q-73; owner approval 2026-12-15 with additions). Draft: deployment needs its own go.

Revision ID: 0113
Revises: 0112  (TEMPORARY down_revision 0099: 0100-0112 are not on main yet; the real parent is set once, at its turn)

It lifts a hold and nothing else: no invoice, payout, settlement or ledger function is called and nothing is paid.
Invoice approval, agency verification, refund evidence and the funds rules still decide later whether anything is paid.

* agency_commission_releasable(agency): every held accrual and why an administrator may not release it (refusal NULL: may).
  for_cause                a for-cause hold on the partnership or the whole agency, decided or not, a for-cause ending,
                           or an agency with no portal access: only the owner (0080's function accepts a decided hold)
  agency_suspended, agency_closed, partnership_not_ended, not_active_at_checkout
  payment_blocked          a dispute, refund or accounting hold is open on the donation (0084's payment_payout_block_rows)
  nothing_left             fully refunded
* agency_commission_release(agency, donations, net, currency, digest, reason): all or nothing. The agency row, then
  0074's advisory lock, as every writer of payability; the step-up grant (NO ACTOR ARGUMENT: the actor is the grant's
  user, an active administrator in this transaction; without a grant it refuses, in draft too); then the list is computed
  again here and must be exactly what was signed; then 0080's unchanged agency_commission_hold_lift, whose own checks
  stay; then the history row. One lift per donation is a key of 0080, so a repeat or a second administrator finds nothing.
* agency_commission_releases: append-only, one row per release: who (no FK: it outlives the account) and the grant.
  Lifts without a row here are the database owner's.
* every release writes its own operator alert (system_alerts, kind agency_commission_released: ids and the count, never
  an amount) in the release's transaction: no committed release without its notice, no notice for a release that rolled
  back. Written directly, not by system_alert_record, whose limit of 60 per kind and hour writes nothing above it.
  Discord delivery comes later, from the row, and never touches the release.

Digest: SHA-256 over the lines "<donation id>:<net minor>", sorted by id, joined by newlines.

Until PR 285 redraws agency_affiliation_was_active (false for everyone today), every item reads not_active_at_checkout.
Downgrade refuses (changing nothing) while a release exists.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0113"
down_revision = "0099"  # TEMPORARY: 0112 at its turn (see above)
branch_labels = None
depends_on = None
HERE = pathlib.Path(__file__).resolve()


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem[:13]}_for_0113", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _previous_actions() -> tuple:
    """The step-up action list of the newest earlier migration that defines one, whatever the chain (0099's rule)."""
    for path in sorted(HERE.parent.glob("[0-9]*_*.py"), reverse=True):
        if path.name[:4] < revision and re.search(r"^ACTIONS = ", path.read_text(encoding="utf-8"), re.M):
            return tuple(_load(path).ACTIONS)
    raise RuntimeError("no earlier step-up action list")


EVERYONE = _load(HERE.parents[1] / "runtime_roles.py").everyone()
INVOICE_LOCK = _load(HERE.with_name("0074_agency_invoicing.py")).LOCK_SPACE
OLD_ACTIONS = _previous_actions()
ACTION = "agency.commission.release"
ALERT_KIND = "agency_commission_released"  # app.alerts.DB_ONLY_KINDS
ACTIONS = OLD_ACTIONS + (ACTION,)  # app.stepup.canonical.ACTIONS
MAX_DONATIONS = 500

SEC = "SECURITY DEFINER SET search_path = pg_catalog, pg_temp"
RELEASES = "public.agency_commission_releases"
RELEASABLE = "public.agency_commission_releasable(uuid)"
RELEASE = "public.agency_commission_release(uuid, uuid[], bigint, text, text, text)"
FUNCTIONS = (RELEASABLE, RELEASE)

TABLE_SQL = f"""
    CREATE TABLE {RELEASES} (
        lift_id uuid PRIMARY KEY REFERENCES public.agency_commission_hold_lifts(id) ON DELETE RESTRICT,
        agency_id uuid NOT NULL REFERENCES public.agencies(id) ON DELETE RESTRICT,
        actor_user_id uuid NOT NULL,  -- the step-up grant's user (no FK: the record keeps the identity)
        grant_id uuid NOT NULL UNIQUE,
        digest text NOT NULL CHECK (digest ~ '^[0-9a-f]{{64}}$'),
        created_at timestamptz NOT NULL DEFAULT now()
    )
"""

# shortcut: payment_payout_block_rows() reads every paid donation; give it a donation filter if this page gets slow
RELEASABLE_SQL = f"""
    CREATE FUNCTION public.agency_commission_releasable(p_agency uuid)
    RETURNS TABLE (donation_id uuid, affiliation_id uuid, currency text, net_minor bigint, posted_at timestamptz,
                   ended_at timestamptz, refusal text)
    LANGUAGE sql STABLE {SEC} AS $$
        SELECT h.donation_id, h.affiliation_id, h.currency, h.net_minor, h.posted_at, f.terminated_at,
            CASE WHEN f.termination_cause = 'for_cause' OR public.agency_portal_access(g.id) = 'none'
                      OR EXISTS (SELECT 1 FROM public.agency_for_cause_holds c WHERE c.agency_id = g.id
                                 AND (c.affiliation_id IS NULL OR c.affiliation_id = h.affiliation_id)) THEN 'for_cause'
                 WHEN g.status = 'suspended' THEN 'agency_suspended'
                 WHEN h.reason <> 'affiliation_not_active' THEN h.reason
                 WHEN f.state <> 'terminated' THEN 'partnership_not_ended'
                 WHEN f.termination_cause = 'agency_closed' THEN 'agency_closed'
                 WHEN public.agency_affiliation_was_active(h.affiliation_id, d.created_at) IS NOT TRUE
                      THEN 'not_active_at_checkout'
                 WHEN b.donation_id IS NOT NULL THEN 'payment_blocked'
                 WHEN h.net_minor <= 0 THEN 'nothing_left' END
        FROM public.agencies g
        CROSS JOIN LATERAL public.agency_commission_held(g.id) h
        JOIN public.agency_affiliations f ON f.id = h.affiliation_id
        LEFT JOIN public.donations d ON d.id = h.donation_id
        LEFT JOIN (SELECT DISTINCT r.donation_id FROM public.payment_payout_block_rows() r) b
               ON b.donation_id = h.donation_id
        WHERE g.id = p_agency
    $$
"""

RELEASE_SQL = f"""
    CREATE FUNCTION public.agency_commission_release(p_agency uuid, p_donations uuid[], p_net_minor bigint,
        p_currency text, p_digest text, p_reason text, OUT o_result text, OUT o_release uuid)
    LANGUAGE plpgsql {SEC} AS $$
    DECLARE v_reason text := btrim(p_reason); v_count integer := COALESCE(cardinality(p_donations), 0);
            v_grant uuid; v_actor uuid; n integer; v_net bigint; v_currencies text[]; v_digest text;
    BEGIN
        IF v_count NOT BETWEEN 1 AND {MAX_DONATIONS} OR p_net_minor IS NULL OR COALESCE(p_currency, '') !~ '^[A-Z]{{3}}$'
           OR COALESCE(p_digest, '') !~ '^[0-9a-f]{{64}}$' OR COALESCE(char_length(v_reason), 0) NOT BETWEEN 1 AND 500 THEN
            o_result := 'bad_request'; RETURN;
        END IF;
        PERFORM 1 FROM public.agencies g WHERE g.id = p_agency FOR UPDATE;
        IF NOT FOUND THEN
            o_result := 'not_found'; RETURN;
        END IF;
        PERFORM pg_advisory_xact_lock({INVOICE_LOCK}, hashtext(p_agency::text));
        v_grant := public.stepup_authorize('{ACTION}', 'agency:' || p_agency, jsonb_build_object('count', v_count,
            'currency', p_currency, 'digest', p_digest, 'net_minor', p_net_minor, 'reason', v_reason),
            'agency_commission_releases.insert');
        IF v_grant IS NULL THEN  -- draft enforcement, no grant: never for money
            o_result := 'step_up_required'; RETURN;
        END IF;
        -- refusals from here on: the caller rolls back, which returns the grant unspent
        SELECT u.id INTO v_actor FROM public.stepup_grants s JOIN public.users u ON u.id = s.user_id
        WHERE s.id = v_grant AND u.role = 'admin' AND u.is_active FOR SHARE OF u;
        IF NOT FOUND THEN
            o_result := 'not_authorized'; RETURN;
        END IF;
        SELECT count(*), sum(r.net_minor), array_agg(DISTINCT r.currency), encode(sha256(convert_to(string_agg(
                   r.donation_id::text || ':' || r.net_minor::text, E'\\n' ORDER BY r.donation_id), 'UTF8')), 'hex')
        INTO n, v_net, v_currencies, v_digest
        FROM public.agency_commission_releasable(p_agency) r
        WHERE r.refusal IS NULL AND r.donation_id = ANY (p_donations);
        IF n <> v_count OR v_net IS DISTINCT FROM p_net_minor OR v_currencies IS DISTINCT FROM ARRAY[p_currency]
           OR v_digest IS DISTINCT FROM p_digest THEN  -- not what was signed: a refund, a hold or another release since
            o_result := 'changed'; RETURN;
        END IF;
        o_release := public.agency_commission_hold_lift(p_agency, 'active_at_checkout', NULL, NULL, p_donations, n, v_net,
                                                        v_reason);
        INSERT INTO {RELEASES} (lift_id, agency_id, actor_user_id, grant_id, digest)
        VALUES (o_release, p_agency, v_actor, v_grant, v_digest);
        INSERT INTO public.system_alerts (source, severity, message, context)
        VALUES ('admin', 'error', '{ALERT_KIND}', jsonb_build_object('kind', '{ALERT_KIND}', 'agency_id', p_agency,
                                                                     'release_id', o_release, 'count', n));
        o_result := 'released';
    END $$
"""


def _action_check(actions, valid: bool = True) -> None:
    op.execute("ALTER TABLE public.stepup_challenges DROP CONSTRAINT stepup_challenges_action_check")
    op.execute("ALTER TABLE public.stepup_challenges ADD CONSTRAINT stepup_challenges_action_check CHECK (action IN ("
               + ", ".join(f"'{a}'" for a in actions) + f")){'' if valid else ' NOT VALID'}")


def upgrade() -> None:
    _action_check(ACTIONS)
    op.execute(TABLE_SQL)
    op.execute(f"CREATE TRIGGER agency_commission_releases_append_only BEFORE UPDATE OR DELETE ON {RELEASES} "
               "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(f"CREATE TRIGGER agency_commission_releases_append_only_truncate BEFORE TRUNCATE ON {RELEASES} "
               "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
    op.execute(RELEASABLE_SQL)
    op.execute(RELEASE_SQL)
    op.execute(f"REVOKE ALL ON {RELEASES} FROM {EVERYONE}")
    op.execute(f"GRANT SELECT ON {RELEASES} TO hyperchat_app, hyperchat_readonly")
    op.execute(f"REVOKE ALL ON FUNCTION {', '.join(FUNCTIONS)} FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {', '.join(FUNCTIONS)} TO hyperchat_app")


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {RELEASES}) THEN
                RAISE EXCEPTION 'downgrade of 0113 stopped: commission releases are recorded (nothing was changed); '
                                'the operational rollback is a restore';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {', '.join(FUNCTIONS)}")
    op.execute(f"DROP TABLE {RELEASES}")
    _action_check(OLD_ACTIONS, valid=False)  # challenges already issued for the action stay as history
