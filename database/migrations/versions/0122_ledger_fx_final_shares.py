"""Final exchange rate for both shares: the creator's and the platform's INR follow the evidenced rate (Q-10, plan 7.6).

Revision ID: 0122 (reserved by the owner 2026-12-20)
Revises: 0118 (to be moved onto 0121 when 0119-0121 exist)

0098 records the evidenced settlement rate of a non-INR donation and the whole difference as one `fx` memo entry; the
shares stayed at the provisional rate. This migration moves them, by ADDED entries only:

* entry kind fx_final_share (components gross, creator, tds, platform, and commission when one was accrued): the signed
  INR difference between the share as booked and the share at the final rate, at the fee snapshot stored with the
  donation. amount_minor is 0 (the paid currency never changes). It splits what 0098's `fx` memo already states and is
  never added to that memo. A slice that does not move has no entry.
* ledger_fx_share_settlements: one append-only record per donation, the ONLY marker that the shares are final (a zero
  difference and a fully refunded donation have no entries).
* ledger_fx_shares_settle(donation) and its walker: settle through 0098, then settle on what is left after refunds.
  It waits (held, reversal_pending) while PAY-15 holds the donation or the ledger has not mirrored a refund.
* Both posters (0067, 0083) reverse a refund that comes after it on the final INR, so a full refund ends at zero.
  ledger_reversal_state (0072), the commission poster (0073) and the margin view (0081) read the final shares.
* Payouts: ledger_payout_figures withholds exactly the foreign donation whose shares are not final, or whose evidence
  changed afterwards (ledger_fx_settlement_conflicts, written by 0098's own refusal); the batch close no longer
  excludes the whole creator (0090's fx_unreconciled; the CHECK value stays for old lines), nor does the admin summary.
* The administrators' entry list (0093) accepts the new kind as a filter.

Nothing runs either function: EXECUTE is the owner's only, as 0098's. Until the owner runs them, every foreign donation
stays withheld. Existing settlement records are not touched here: the same walker gives them their shares.
"""

import importlib.util
import pathlib
import re

from alembic import op

revision = "0122"
down_revision = "0118"
branch_labels = None
depends_on = None

_HERE = pathlib.Path(__file__).parent


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _once(sql: str, old: str, new: str) -> str:
    assert sql.count(old) == 1, (sql.count(old), old)
    return sql.replace(old, new)


def _replace_fn(sql: str) -> str:
    return sql if "CREATE OR REPLACE FUNCTION " in sql else _once(sql, "CREATE FUNCTION ", "CREATE OR REPLACE FUNCTION ")


_LEDGER = _load(_HERE / "0067_ledger_foundation.py")
_SEAMS = _load(_HERE / "0072_ledger_reversal_seams.py")
_COMMISSION = _load(_HERE / "0073_agency_commission_accrual.py")
_FIGURES = _load(_HERE / "0075_ledger_payout_shadow.py")
_MARGINS = _load(_HERE / "0081_agency_margins.py")
_READS = _load(_HERE / "0093_ledger_admin_reads.py")
_STRIPE = _load(_HERE / "0083_ledger_stripe_postings.py")
_EXPORT = _load(_HERE / "0097_ledger_payout_export.py")
_SETTLE = _load(_HERE / "0098_ledger_fx_settlements.py")
_SUMMARY = _load(_HERE / "0100_ledger_payout_block_reasons.py")
_ROLES = _load(_HERE.parent / "runtime_roles.py")

LOCK_SPACE = _LEDGER.LOCK_SPACE  # the ledger's per-donation advisory lock
EVERYONE = _ROLES.everyone()
KIND = "fx_final_share"
SHARES, CONFLICTS = "public.ledger_fx_share_settlements", "public.ledger_fx_settlement_conflicts"
TABLES = (SHARES, CONFLICTS)
APPLY = "public.ledger_fx_shares_settle(uuid)"
PENDING = "public.ledger_fx_shares_settle_pending(integer)"

TABLE_SQL = (f"""
    CREATE TABLE {SHARES} (
        donation_id uuid PRIMARY KEY,  -- no FK, as ledger_entries; one final settlement per donation
        streamer_id uuid NOT NULL,
        settlement_id bigint NOT NULL UNIQUE REFERENCES public.ledger_fx_settlements (id),
        final_gross_inr_paise bigint NOT NULL CHECK (final_gross_inr_paise > 0),  -- before any refund
        reversed_minor bigint NOT NULL CHECK (reversed_minor >= 0),  -- refunded when the shares were settled
        gross_change_paise bigint NOT NULL,
        creator_change_paise bigint NOT NULL,
        tds_change_paise bigint NOT NULL,
        platform_change_paise bigint NOT NULL,
        commission_change_paise bigint NOT NULL,  -- inside the platform share, 0 without an accrual
        settled_at timestamptz NOT NULL DEFAULT now(),
        CHECK (gross_change_paise = creator_change_paise + tds_change_paise + platform_change_paise)
    )
""", f"""
    CREATE TABLE {CONFLICTS} (
        donation_id uuid PRIMARY KEY,  -- the first conflict withholds the donation; nothing here releases it
        settlement_id bigint NOT NULL REFERENCES public.ledger_fx_settlements (id),
        recorded_at timestamptz NOT NULL DEFAULT now()
    )
""")

# (constraint, definition after): the definition before is 0083's, cut from its own list
_BEFORE = {name: after for name, _, after in _STRIPE.CHECKS}
CHECKS = (
    ("ledger_entries_entry_kind_check", _once(_BEFORE["ledger_entries_entry_kind_check"], f"'{_STRIPE.FX_KIND}')",
                                              f"'{_STRIPE.FX_KIND}', '{KIND}')")),
    ("ledger_entries_kind_component", _BEFORE["ledger_entries_kind_component"]
     + f" OR (entry_kind = '{KIND}' AND component <> 'fx')"),
    ("ledger_entries_recognition", _once(_BEFORE["ledger_entries_recognition"], f"'{_STRIPE.FX_KIND}')",
                                         f"'{_STRIPE.FX_KIND}', '{KIND}')")),
    # a signed, non-zero INR difference keyed by its settlement record's id, as 0098's memo entry
    ("ledger_entries_fx_final_share", f"entry_kind <> '{KIND}' OR (amount_minor = 0 AND amount_inr_paise <> 0 AND "
                                      "source_version > 0 AND reversed_target_minor IS NULL)"),
)


# ── the posters: a refund after the final rate reverses the FINAL shares ─────────
# With a share settlement, the figures the rest of the body works on are restated once: the original allocation is the
# rule at the final gross, and `c` (reversed so far) is that allocation minus what the ledger now holds. Everything
# below then posts the difference to the rule on what remains, unchanged. Without a settlement nothing differs.
def _final_reversal(sql: str) -> str:
    sql = _once(sql, "        v_out text := 'unchanged';\n",
                "        v_out text := 'unchanged';\n        v_final bigint;\n        moved record;\n")
    return _once(sql, "        v_rc := v_c - public.ledger_rule_creator(s.amount_minor - v_r, s.fee_bp, s.tds_bp);\n", f"""\
        SELECT f.final_gross_inr_paise INTO v_final FROM {SHARES} f WHERE f.donation_id = d.id;
        IF FOUND THEN
            SELECT COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'gross'), 0) AS g,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'creator'), 0) AS c,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'tds'), 0) AS t
                INTO moved FROM public.ledger_entries l WHERE l.donation_id = d.id AND l.entry_kind = '{KIND}';
            c.gi := c.gi - moved.g + v_final - s.amount_inr_paise;
            c.ci := c.ci - moved.c + public.ledger_rule_creator(v_final, s.fee_bp, s.tds_bp) - v_ci;
            c.ti := c.ti - moved.t + public.ledger_rule_tds(v_final, s.tds_bp) - v_ti;
            c.pi := c.gi - c.ci - c.ti;  -- the platform is the remainder, before and after
            v_ci := public.ledger_rule_creator(v_final, s.fee_bp, s.tds_bp);
            v_ti := public.ledger_rule_tds(v_final, s.tds_bp);
            s.amount_inr_paise := v_final;
            v_ri := div(v_final::numeric * v_r, s.amount_minor)::bigint;
        END IF;
        v_rc := v_c - public.ledger_rule_creator(s.amount_minor - v_r, s.fee_bp, s.tds_bp);
""")


POST_SQL = _final_reversal(_replace_fn(_LEDGER.POST_SQL))
POST_STRIPE_SQL = _final_reversal(_replace_fn(_STRIPE.POST_SQL))

# ── 0072's seam: the version is a REFUND's (a settlement id would hide the next refund from the commission poster) ──
STATE_SQL = _once(_replace_fn(_SEAMS.STATE_SQL), "SELECT max(l.source_version),",
                  "SELECT COALESCE(max(l.source_version) FILTER (WHERE l.entry_kind = 'component_reversal'), 0),")
for _kind, _component in (("gross_recognized", "gross"), ("platform_allocation", "platform")):
    STATE_SQL = _once(STATE_SQL, f"sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = '{_kind}')",
                      f"sum(l.amount_inr_paise) FILTER (WHERE l.component = '{_component}'\n"
                      f"                                                            AND l.entry_kind IN ('{_kind}', '{KIND}'))")

# ── 0073: what the settlement already moved counts as posted, so a later step only posts the rest ────────────────
COMMISSION_SQL = _once(_replace_fn(_COMMISSION.POST_SQL), """\
        SELECT max(l.source_version) FILTER (WHERE l.component = 'commission') AS kv,
""", """\
        SELECT max(l.source_version) FILTER (WHERE l.component = 'commission'
                                             AND l.entry_kind = 'component_reversal') AS kv,
""")
COMMISSION_SQL = _once(COMMISSION_SQL, """\
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = 'commission'), 0)::bigint AS rki
            INTO r FROM public.ledger_entries l
            WHERE l.donation_id = p_donation AND l.entry_kind = 'component_reversal';
""", f"""\
               COALESCE(sum(CASE l.entry_kind WHEN '{KIND}' THEN -l.amount_inr_paise ELSE l.amount_inr_paise END)
                        FILTER (WHERE l.component = 'commission'), 0)::bigint AS rki
            INTO r FROM public.ledger_entries l
            WHERE l.donation_id = p_donation AND l.entry_kind IN ('component_reversal', '{KIND}');
""")

# ── 0081's INR columns: net of the final shares; the cost base is the settled gross (recognition plus 0098's memo) ──
MARGIN_SQL = _replace_fn(_MARGINS.MARGIN_VIEW_SQL)
for _kind, _component in (("gross_recognized", "gross"), ("platform_allocation", "platform")):
    MARGIN_SQL = _once(MARGIN_SQL, f"sum(CASE WHEN l.entry_kind = '{_kind}' THEN l.amount_inr_paise\n",
                       f"sum(CASE WHEN l.entry_kind = '{_kind}' THEN l.amount_inr_paise\n"
                       f"                                         WHEN l.entry_kind = '{KIND}' AND l.component = '{_component}'\n"
                       "                                         THEN l.amount_inr_paise\n")
MARGIN_SQL = _once(MARGIN_SQL, "sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'gross_recognized'),",
                   "sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind IN ('gross_recognized',\n"
                   f"                                                                               '{_STRIPE.FX_KIND}')),")
MARGIN_SQL = _once(MARGIN_SQL, """\
                       COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                                AND l.component = 'commission'), 0)::bigint AS kri
""", f"""\
                       COALESCE(sum(CASE l.entry_kind WHEN '{KIND}' THEN -l.amount_inr_paise ELSE l.amount_inr_paise END)
                                FILTER (WHERE l.entry_kind IN ('component_reversal', '{KIND}')
                                        AND l.component = 'commission'), 0)::bigint AS kri
""")

# ── 0098: its refusal also leaves the durable marker the payout figures read ─────
SETTLE_SQL = _once(_replace_fn(_SETTLE.SETTLE_SQL), "            RETURN 'refused_conflict';\n", f"""\
            INSERT INTO {CONFLICTS} (donation_id, settlement_id) VALUES (p_donation, r.id)
                ON CONFLICT (donation_id) DO NOTHING;
            RETURN 'refused_conflict';
""")

# ── payouts: withhold the one donation, not the creator ──────────────────────────
FIGURES_SQL = _once(_replace_fn(_FIGURES.FIGURES_SQL), "min(l.provider) AS provider, max(l.fee_bp) AS fee_bp,\n",
                    "min(l.provider) AS provider, max(l.fee_bp) AS fee_bp,\n"
                    "                   bool_or(l.currency <> 'INR') AS non_inr,\n")
FIGURES_SQL = _once(FIGURES_SQL, "AND (pr.hold IS NOT NULL OR 'F-OPEN' = ANY (pr.flags))) AS held,\n", f"""\
AND (pr.hold IS NOT NULL OR 'F-OPEN' = ANY (pr.flags)))
                   -- L-FX-1: a non-INR donation until both shares are at the final rate, and again (now, whatever
                   -- as_of) once its settlement evidence changed
                   OR (d.non_inr AND (NOT EXISTS (SELECT 1 FROM {SHARES} fs WHERE fs.donation_id = d.donation_id
                                                  AND fs.settled_at <= p_as_of)
                                      OR EXISTS (SELECT 1 FROM {CONFLICTS} fc
                                                 WHERE fc.donation_id = d.donation_id))) AS held,
""")
_FX_BRANCH = re.compile(r"\n +-- L-FX-1: a provisional ECB INR figure.*?THEN 'fx_unreconciled'(?=\n)", re.S)


def _without_fx_branch(sql: str) -> str:
    out, n = _FX_BRANCH.subn("", sql)
    assert n == 1 and "fx_unreconciled" not in out
    return out


CLOSE_SQL = _without_fx_branch(_EXPORT.CLOSE_SQL)
SUMMARY_SQL = _without_fx_branch(_SUMMARY.SUMMARY_SQL)
ENTRIES_SQL = _once(_replace_fn(_READS.ENTRIES_SQL), f"({_READS.KINDS_SQL})", f"({_READS.KINDS_SQL}, '{KIND}')")

# ── the settlement of the shares ─────────────────────────────────────────────────
APPLY_SQL = f"""
    CREATE FUNCTION public.ledger_fx_shares_settle(p_donation uuid) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        d record;
        f record;
        g record;
        n record;
        k record;
        v_out text;
        v_rest bigint;
        v_c bigint;
        v_t bigint;
        v_k bigint := 0;
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- the posters' and 0098's lock: no refund, commission or second settlement interleaves
        PERFORM pg_catalog.pg_advisory_xact_lock({LOCK_SPACE}, pg_catalog.hashtext(p_donation::text));
        v_out := public.ledger_fx_settle(p_donation);  -- records the evidenced rate, or proves the record still holds
        IF v_out NOT IN ('settled', 'settled_zero', 'already_settled') THEN
            RETURN v_out;
        ELSIF EXISTS (SELECT 1 FROM {SHARES} x WHERE x.donation_id = p_donation) THEN
            RETURN 'already_final';
        END IF;
        SELECT x.id, x.settled_inr_paise INTO STRICT f FROM public.ledger_fx_settlements x WHERE x.donation_id = p_donation;
        SELECT l.streamer_id, l.currency, l.amount_minor, l.provider, l.account, l.provider_payment_id,
               l.exchange_rate_id, l.exchange_rate_inr, l.fee_bp, l.tds_bp, l.rule_digest INTO STRICT g
            FROM public.ledger_entries l WHERE l.donation_id = p_donation AND l.entry_kind = 'gross_recognized';
        SELECT pr.hold, e.reversed_after_paise INTO d
            FROM public.donations x
            LEFT JOIN public.donation_reversals pr ON pr.donation_id = x.id
            LEFT JOIN LATERAL (
                SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                ORDER BY ce.id DESC LIMIT 1) e ON true
            WHERE x.id = p_donation;
        -- what the ledger holds now, per component: INR net of refunds
        SELECT COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = 'gross'
                                                    AND l.entry_kind = 'component_reversal'), 0)::bigint AS reversed,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'gross'), 0)::bigint AS g,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'creator'), 0)::bigint AS c,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'tds'), 0)::bigint AS t,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'platform'), 0)::bigint AS p,
               COALESCE(sum(v.inr) FILTER (WHERE l.component = 'commission'), 0)::bigint AS k
            INTO n FROM public.ledger_entries l
            CROSS JOIN LATERAL (SELECT CASE l.entry_kind WHEN 'component_reversal' THEN -l.amount_inr_paise
                                                         ELSE l.amount_inr_paise END AS inr) v
            WHERE l.donation_id = p_donation;
        IF d.hold IS NOT NULL THEN
            RETURN 'held';  -- frozen while PAY-15 holds it, as the posters
        ELSIF LEAST(GREATEST(COALESCE(d.reversed_after_paise, 0), 0), g.amount_minor) <> n.reversed THEN
            RETURN 'reversal_pending';  -- the ledger has not mirrored PAY-15 yet: what is left is unknown
        END IF;
        v_rest := f.settled_inr_paise - div(f.settled_inr_paise::numeric * n.reversed, g.amount_minor)::bigint;
        v_c := public.ledger_rule_creator(v_rest, g.fee_bp, g.tds_bp);
        v_t := public.ledger_rule_tds(v_rest, g.tds_bp);
        IF v_c + v_t > v_rest THEN
            RETURN 'refused_rule_bounds';  -- only reachable with TDS > 0 (L-TDS-1): no share moves
        END IF;
        -- OPEN (Q-10, owner): commission follows the final gross both ways, at its stored rate, never above the
        -- platform share. A lower rate must lower it (OD-P8-3); a higher one raising it is the proposal.
        SELECT a.applied_bp AS bp, a.affiliation_id INTO k FROM public.agency_commission_accruals a
            WHERE a.donation_id = p_donation;
        IF FOUND THEN
            v_k := LEAST(public.ledger_rule_tds(v_rest, k.bp), v_rest - v_c - v_t) - n.k;
        END IF;
        INSERT INTO {SHARES} (donation_id, streamer_id, settlement_id, final_gross_inr_paise, reversed_minor,
                gross_change_paise, creator_change_paise, tds_change_paise, platform_change_paise, commission_change_paise)
            VALUES (p_donation, g.streamer_id, f.id, f.settled_inr_paise, n.reversed, v_rest - n.g, v_c - n.c,
                    v_t - n.t, v_rest - v_c - v_t - n.p, v_k);
        INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                source_version, agreement_id, rate_bp, rule_digest)
            SELECT p_donation, g.streamer_id, '{KIND}', s.component, g.currency, 0, s.inr, g.provider, g.account,
                   g.provider_payment_id, g.exchange_rate_id, g.exchange_rate_inr, f.id,
                   CASE s.component WHEN 'commission' THEN k.affiliation_id END,
                   CASE s.component WHEN 'commission' THEN k.bp END, g.rule_digest
            FROM (VALUES ('gross', v_rest - n.g), ('creator', v_c - n.c), ('tds', v_t - n.t),
                         ('platform', v_rest - v_c - v_t - n.p), ('commission', v_k)) AS s(component, inr)
            WHERE s.inr <> 0;
        RETURN 'final';
    END $$
"""

PENDING_SQL = f"""
    CREATE FUNCTION public.ledger_fx_shares_settle_pending(p_max integer) RETURNS jsonb
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        r record;
        v_out text;
        v_final integer := 0;
        v_counts jsonb := '{{}}'::jsonb;
    BEGIN
        IF p_max IS NULL OR p_max < 1 OR p_max > 1000 THEN
            RAISE EXCEPTION 'max is between 1 and 1000' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- 0098's walker (ledger_fx_settle_pending) writes the records; this one follows them, oldest first.
        -- shortcut: a waiting one (held, refund not mirrored, conflict) is visited every pass; page it if many wait
        FOR r IN SELECT f.donation_id FROM public.ledger_fx_settlements f
                 WHERE NOT EXISTS (SELECT 1 FROM {SHARES} s WHERE s.donation_id = f.donation_id) ORDER BY f.id
        LOOP
            v_out := public.ledger_fx_shares_settle(r.donation_id);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
            v_final := v_final + (v_out = 'final')::integer;
            EXIT WHEN v_final >= p_max;
        END LOOP;
        RETURN v_counts;
    END $$
"""

ROLES_SQL = ", ".join(f"'{r}'" for r in (*_ROLES.ALL_RUNTIME, "public"))
SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        t text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{ROLES_SQL}] LOOP
            FOREACH t IN ARRAY ARRAY['{SHARES}', '{CONFLICTS}'] LOOP
                IF has_table_privilege(g, t, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                   OR has_table_privilege(g, t, 'SELECT') <> (g = 'hyperchat_readonly') THEN
                    bad := bad || format('%s on %s', g, t);
                END IF;
            END LOOP;
            FOREACH t IN ARRAY ARRAY['{APPLY}', '{PENDING}', '{_SETTLE.SETTLE}'] LOOP
                IF has_function_privilege(g, t, 'EXECUTE') THEN
                    bad := bad || format('%s EXECUTE %s', g, t);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0122 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    for sql in TABLE_SQL:
        op.execute(sql)
    for table in TABLES:
        name = table.removeprefix("public.")
        op.execute(f"CREATE TRIGGER {name}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {name}_append_only_truncate BEFORE TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        # the payout figures read it: every writer takes the payout lock shared (0097's fence)
        op.execute(f"CREATE TRIGGER {name}_payout_fence AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.payout_source_fence()")
        op.execute(f"REVOKE ALL ON {table} FROM {EVERYONE}")  # 0007's default privileges
        op.execute(f"GRANT SELECT ON {table} TO hyperchat_readonly")
    for name, after in CHECKS:
        if name in _BEFORE:
            op.execute(f"ALTER TABLE public.ledger_entries DROP CONSTRAINT {name}")
        op.execute(f"ALTER TABLE public.ledger_entries ADD CONSTRAINT {name} CHECK ({after})")
    for sql in (POST_SQL, POST_STRIPE_SQL, STATE_SQL, COMMISSION_SQL, MARGIN_SQL, SETTLE_SQL, FIGURES_SQL, CLOSE_SQL,
                SUMMARY_SQL, ENTRIES_SQL, APPLY_SQL, PENDING_SQL):  # a replaced function keeps its owner and grants
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {APPLY}, {PENDING} FROM {EVERYONE}")
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {SHARES}) OR EXISTS (SELECT 1 FROM {CONFLICTS}) THEN
                RAISE EXCEPTION 'downgrade of 0122 refused: final shares or evidence conflicts are recorded (rollback '
                                'of a deployed ledger is a restore)';
            END IF;
        END $$
    """)
    op.execute(f"DROP FUNCTION {PENDING}, {APPLY}")
    for sql in (_LEDGER.POST_SQL, _STRIPE.POST_SQL, _SEAMS.STATE_SQL, _COMMISSION.POST_SQL, _MARGINS.MARGIN_VIEW_SQL,
                _SETTLE.SETTLE_SQL, _FIGURES.FIGURES_SQL, _EXPORT.CLOSE_SQL, _SUMMARY.SUMMARY_SQL,
                _READS.ENTRIES_SQL):
        op.execute(_replace_fn(sql))
    for name, _ in reversed(CHECKS):
        op.execute(f"ALTER TABLE public.ledger_entries DROP CONSTRAINT {name}")
        if name in _BEFORE:
            op.execute(f"ALTER TABLE public.ledger_entries ADD CONSTRAINT {name} CHECK ({_BEFORE[name]})")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE {table}")
