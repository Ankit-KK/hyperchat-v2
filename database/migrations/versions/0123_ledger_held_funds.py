"""Held funds of rejected donations: only an approved donation is payable (Q-25, Q-132).

Revision ID: 0123 (reserved by the owner 2026-12-20)
Revises: 0122

The payout figures follow the moderation status of each donation, and the money of a rejected one is held apart.

* Payable needs approval. ledger_payout_figures withholds every donation that is not approved, by its status at that moment
  and without a switch: it can only block. Approval releases nothing else: every other gate stays (Q-132). The retained
  platform share leaves a rejected donation out. The per-donation rows behind the figures are now a function of their own,
  ledger_payout_donations, because the build records which donations it included.
* "Already paid out" (ledger_payout_exported): a donation counts as paid under an unvoided instruction that included it and
  whose batch was EXPORTED. Rejected after that, nothing moves and it stays in the figure: withholding it would lower the
  next payout by itself. app.ledger.check lists it for the owner. An instruction that is not exported does not count.
* A rejection between the build and the export refuses the batch (balance_changed), whatever else the creator earned
  meanwhile: ledger_payout_batch_problem, behind approve, manifest and export, looks at every donation recorded for an
  instruction of the batch, not only at the creator's balance, and each must be payable at that moment. An instruction
  without such a record is refused as well. A rejection and a payout step exclude each other (0097's fence on donations):
  committed first, it is seen and the batch refused; otherwise it waits for the step, and after an export it counts as
  already paid out. Rejecting the batch voids its instructions, and the next build pays what is payable then.
  ledger_payout_shadow_build records what it includes (ledger_payout_instruction_donations, and donations_recorded on the
  instruction). An instruction from before 0123 has no such record: any that COULD have included the donation counts,
  unless its batch is still unexported.
* Held funds. ledger_held_sync(donation) moves what is left of a rejected donation out of the creator's, the platform's
  (and TDS) shares into the component `held`, and reverses its agency commission, by ADDED entries of the kind held_move
  (signed; one step per ledger_held_moves record; without the commission each step sums to zero). It always posts the
  difference to the target (all of it while rejected, nothing while approved, unchanged while pending), so a later refund,
  a lost dispute or the final exchange rate changes the held money and not the shares, and any number of rejections and
  approvals moves it once per change. It waits while PAY-15 holds the donation or a refund is not mirrored.
* NO function releases or uses the held money. Its use needs the accountant and the owner's own approval.
* Every other reader works on the shares themselves and leaves held_move out (ledger_fx_shares_settle and
  ledger_fx_account_holds are replaced for that; the posters read their own kinds only).
* Agency commission: none is accrued on a donation that is not approved, and an accrued one is blocked
  (agency_commission_block_reason: donation_not_approved) for the invoice balance, the eligibility writer and the margins.
* Donations booked before the owner first switches the walker on are listed by app.ledger.check, never moved.

Payouts stay closed until their safeguards are installed. payout_safeguards_missing() names what is still required for
creator payouts, agency_payment_safeguards_missing() for agency payments. A trigger before every INSERT into the tables of
SAFEGUARDED refuses the row (SQLSTATE HC123) while its list is not empty or not known: no approver is recorded, no manifest,
export, delivery or clearance is written, no agency payment is recorded and the agency payment switch is not turned on
(turning it off, and the eligibility switch, stay possible). Rupee and foreign donations alike. No setting, table or switch
changes an answer: only a later migration takes out the entry it brings, and no entry opens the other list. The database
owner can still remove a trigger; app.payments.verify reports that. An empty list does not authorize a payout. The upgrade
stops while a payout clearance is still valid or the agency payment switch is on.

Activation: ledger_held_funds_switch, 0096's pattern (owner-only writer, append-only, no row = off, no row is inserted).
hyperchat_ledger_poster may execute the gated walker only. No program calls it yet. The figures do not wait for the walker
to withhold a donation. The one difference with the walker on: a donation approved again is payable only after its money was
moved back. Pending donations move nothing.
"""

import importlib.util
import pathlib

from alembic import op

revision = "0123"
down_revision = "0122"
branch_labels = None
depends_on = None

_HERE = pathlib.Path(__file__).parent


def _load(path: pathlib.Path):
    spec = importlib.util.spec_from_file_location(f"_hyperchat_{path.stem}_for_{revision}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_FX = _load(_HERE / "0122_ledger_fx_final_shares.py")
_HOLDS = _load(_HERE / "0080_agency_suspension_holds.py")
_EXPORT = _load(_HERE / "0097_ledger_payout_export.py")
_once, _replace_fn = _FX._once, _FX._replace_fn

LOCK_SPACE, EVERYONE, POSTER = _FX.LOCK_SPACE, _FX.EVERYONE, _FX.POSTER
READER = "hyperchat_readonly"
KIND, HELD = "held_move", "held"
MOVES = "public.ledger_held_moves"
INCLUDED = "public.ledger_payout_instruction_donations"
SWITCH = "public.ledger_held_funds_switch"
TABLES = (MOVES, INCLUDED, SWITCH)
# 0097's fence: the figures read them from here on
FENCED = (INCLUDED, "public.ledger_payout_batch_lines", "public.ledger_payout_batch_events")
PAID = "public.ledger_payout_exported(uuid, timestamp with time zone)"
DONATIONS = "public.ledger_payout_donations(uuid, timestamp with time zone)"
SYNC = "public.ledger_held_sync(uuid)"
SETTER = "public.ledger_set_held_funds(boolean, text, text, text)"
GATED = "public.ledger_held_pending_gated(integer)"
APPROVED = "('approved', 'auto_approved')"
MISSING = "public.payout_safeguards_missing()"
GUARD = "public.payout_safeguard_guard()"
AGENCY_MISSING = "public.agency_payment_safeguards_missing()"
AGENCY_GUARD = "public.agency_payment_safeguard_guard()"
# every table a creator payout or an agency payment has to write before anything leaves or counts as paid
SAFEGUARDED = {
    "public.ledger_payout_approval_policy": GUARD, "public.ledger_payout_manifests": GUARD,
    "public.ledger_payout_exports": GUARD, "public.ledger_payout_export_deliveries": GUARD,
    "public.payment_payout_clearances": GUARD,
    "public.agency_finance_switches": AGENCY_GUARD, "public.agency_invoice_payments": AGENCY_GUARD,
}

TABLE_SQL = (f"""
    CREATE TABLE {MOVES} (
        id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,  -- the source_version of its entries
        donation_id uuid NOT NULL,  -- no FK, as ledger_entries
        streamer_id uuid NOT NULL,
        moderation_status text NOT NULL CHECK (moderation_status IN ('rejected', 'approved', 'auto_approved')),
        held_minor bigint NOT NULL CHECK (held_minor >= 0),          -- held after this step
        held_inr_paise bigint NOT NULL CHECK (held_inr_paise >= 0),
        moved_at timestamptz NOT NULL DEFAULT now(),
        CHECK (moderation_status = 'rejected' OR (held_minor = 0 AND held_inr_paise = 0))
    )
""", f"CREATE INDEX ledger_held_moves_donation ON {MOVES} (donation_id)", f"""
    CREATE TABLE {INCLUDED} (
        instruction_id bigint NOT NULL REFERENCES public.ledger_payout_instructions (id) ON DELETE RESTRICT,
        donation_id uuid NOT NULL,
        PRIMARY KEY (donation_id, instruction_id)
    )
""", f"CREATE INDEX ledger_payout_instruction_donations_instruction ON {INCLUDED} (instruction_id)",
             _once(_FX._SWITCH.TABLE_SQL, _FX._SWITCH.TABLE, SWITCH))

# (constraint, definition after): the definition before is 0122's, or 0083's for the component list
_BEFORE = {**_FX._BEFORE, **dict(_FX.CHECKS)}
_BEFORE.setdefault("ledger_entries_component_check",
                   "component IN ('gross', 'platform', 'creator', 'tds', 'commission', 'fx')")
_KINDS = f"'{_FX.KIND}', '{_FX.REFUND_KIND}')"
_WITH_KIND = f"{_KINDS[:-1]}, '{KIND}')"
CHECKS = (
    ("ledger_entries_component_check", _once(_BEFORE["ledger_entries_component_check"], "'fx')", f"'fx', '{HELD}')")),
    ("ledger_entries_entry_kind_check", _once(_BEFORE["ledger_entries_entry_kind_check"], _KINDS, _WITH_KIND)),
    ("ledger_entries_recognition", _once(_BEFORE["ledger_entries_recognition"], _KINDS, _WITH_KIND)),
    ("ledger_entries_kind_component", f"(component <> '{HELD}' AND ({_BEFORE['ledger_entries_kind_component']})) OR "
     f"(entry_kind = '{KIND}' AND component IN ('creator', 'platform', 'tds', 'commission', '{HELD}'))"),
    ("ledger_entries_held_move", f"entry_kind <> '{KIND}' OR (source_version > 0 AND reversed_target_minor IS NULL AND "
                                 "(amount_minor <> 0 OR amount_inr_paise <> 0))"),
)

# ── payouts: only an approved donation, and what counts as already paid ──────────
PAID_SQL = f"""
    CREATE FUNCTION public.ledger_payout_exported(p_donation uuid, p_as_of timestamptz)
    RETURNS boolean LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT EXISTS (
            SELECT 1 FROM public.donations x
            JOIN public.ledger_payout_instructions p ON p.streamer_id = x.streamer_id AND p.outcome = 'instructed'
                                                    AND p.as_of < p_as_of
            LEFT JOIN public.ledger_payout_batch_lines l ON l.instruction_id = p.id
            WHERE x.id = p_donation
              AND NOT EXISTS (SELECT 1 FROM public.ledger_payout_instruction_voids v WHERE v.instruction_id = p.id)
              AND CASE WHEN p.donations_recorded
                       THEN EXISTS (SELECT 1 FROM {INCLUDED} i
                                    WHERE i.donation_id = x.id AND i.instruction_id = p.id)
                       ELSE x.created_at <= p.as_of END  -- built before 0123: it could have included it
              AND CASE WHEN l.batch_id IS NULL THEN NOT p.donations_recorded  -- 0075's shadow period, before batches
                       ELSE EXISTS (SELECT 1 FROM public.ledger_payout_batch_events e
                                    WHERE e.batch_id = l.batch_id AND e.event = 'exported') END)
    $$
"""

_SPLIT = "        f AS (\n"
_ROWS, _TOTALS = _FX.FIGURES_SQL.split(_SPLIT)
_HEAD = _ROWS[:_ROWS.index("        d AS (\n")]
_RULES = _HEAD[_HEAD.index("        WITH rules AS ("):]
# 0122's own rows b, one per donation: the shares without held_move entries, withheld by status or while still held
_B = _once(_ROWS[len(_HEAD):], "        e AS (SELECT b.*, b.due AND NOT b.held AS eligible FROM b),\n", "")
_B = _once(_B, "bool_or((l.currency <> 'INR' OR l.provider = 'stripe')) AS converted,\n", f"""\
bool_or((l.currency <> 'INR' OR l.provider = 'stripe')) AS converted,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = '{HELD}'), 0) <> 0 AS parked,
""")
_B = _once(_B, "FILTER (WHERE l.component = 'creator')",
           f"FILTER (WHERE l.component = 'creator' AND l.entry_kind <> '{KIND}')")
_B = _once(_B, "FILTER (WHERE l.component IN ('platform', 'commission'))",
           f"FILTER (WHERE l.component IN ('platform', 'commission') AND l.entry_kind <> '{KIND}')")
_B = _once(_B, "SELECT d.creator, d.retained, d.fee_bp,", """\
SELECT d.donation_id, d.creator, d.fee_bp,
                   -- Q-25: a rejected donation (or one still in the held account) is no platform revenue
                   CASE WHEN d.parked OR (x.moderation_status = 'rejected' AND NOT m.paid) THEN 0 ELSE d.retained END
                       AS retained,""")
_B = _once(_B, "AND fs.settled_at <= p_as_of)) AS held,", f"""\
AND fs.settled_at <= p_as_of))
                   -- Q-132: not approved, unless it was already paid out; or approved and not moved back yet
                   OR d.parked OR (x.moderation_status NOT IN {APPROVED} AND NOT m.paid) AS held,""")
_B = _once(_B, "LEFT JOIN rules r ON r.provider = d.provider),", f"""\
LEFT JOIN rules r ON r.provider = d.provider
            CROSS JOIN LATERAL (SELECT x.moderation_status NOT IN {APPROVED}
                                       AND public.ledger_payout_exported(d.donation_id, p_as_of) AS paid) m)""")
DONATIONS_SQL = f"""
    CREATE FUNCTION public.ledger_payout_donations(p_streamer uuid, p_as_of timestamptz)
    RETURNS TABLE (o_donation_id uuid, o_creator bigint, o_retained bigint, o_fee_bp integer, o_due boolean,
                   o_held boolean, o_reserving boolean, o_reserve_bp integer)
    LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
{_RULES}{_B.rstrip()}
        SELECT b.donation_id, b.creator, b.retained, b.fee_bp, b.due, b.held, b.reserving, b.reserve_bp FROM b
    $$
"""
FIGURES_SQL = _HEAD + """\
        e AS (SELECT b.o_creator AS creator, b.o_retained AS retained, b.o_fee_bp AS fee_bp, b.o_due AS due,
                     b.o_held AS held, b.o_reserving AS reserving, b.o_reserve_bp AS reserve_bp,
                     b.o_due AND NOT b.o_held AS eligible
              FROM public.ledger_payout_donations(p_streamer, p_as_of) b),
""" + _SPLIT + _TOTALS

BUILD_SQL = _once(_FX.BUILD_SQL, "SELECT * INTO f FROM public.ledger_payout_figures(p_streamer, p_as_of);", """\
SELECT g.*, ARRAY(SELECT b.o_donation_id FROM public.ledger_payout_donations(p_streamer, p_as_of) b
                                  WHERE b.o_due AND NOT b.o_held) AS included  -- one statement: one snapshot
                    INTO f FROM public.ledger_payout_figures(p_streamer, p_as_of) g;""")
BUILD_SQL = _once(BUILD_SQL, "review_threshold_inr_paise, rules)", "review_threshold_inr_paise, rules, donations_recorded)")
BUILD_SQL = _once(BUILD_SQL, "t.threshold_inr_paise, f.o_rules)\n                        RETURNING id INTO v_id;\n", f"""\
t.threshold_inr_paise, f.o_rules, true)
                        RETURNING id INTO v_id;
                    IF v_outcome = 'instructed' THEN  -- what this one adds to the unvoided ones before it
                        INSERT INTO {INCLUDED} (instruction_id, donation_id)
                            SELECT v_id, n.id FROM unnest(f.included) AS n(id)
                            WHERE NOT EXISTS (
                                SELECT 1 FROM {INCLUDED} i WHERE i.donation_id = n.id AND NOT EXISTS (
                                    SELECT 1 FROM public.ledger_payout_instruction_voids v
                                    WHERE v.instruction_id = i.instruction_id));
                    END IF;
""")

# Last, so every earlier answer stays what it was: each donation of the batch, besides the creator's balance.
PROBLEM_SQL = _once(_replace_fn(_EXPORT.PROBLEM_SQL),
                    "        RETURN public.ledger_payout_batch_payment_block(p_batch);\n    END $$", f"""\
        RETURN COALESCE(public.ledger_payout_batch_payment_block(p_batch), CASE WHEN EXISTS (
            SELECT 1 FROM public.ledger_payout_batch_lines l
            JOIN public.ledger_payout_instructions p ON p.id = l.instruction_id
            WHERE l.batch_id = p_batch AND l.excluded_reason IS NULL
              AND (NOT p.donations_recorded  -- built before 0123: what it included is not known
                   OR EXISTS (SELECT i.donation_id FROM {INCLUDED} i WHERE i.instruction_id = p.id
                              EXCEPT
                              SELECT d.o_donation_id FROM public.ledger_payout_donations(l.streamer_id, now()) d
                              WHERE d.o_due AND NOT d.o_held))) THEN 'balance_changed' END);
    END $$""")

# ── the readers that sum a component: the shares themselves, without the held money ──
APPLY_SQL = _once(_replace_fn(_FX.APPLY_SQL),
                  "ELSE l.amount_inr_paise END AS inr) v\n            WHERE l.donation_id = p_donation;",
                  "ELSE l.amount_inr_paise END AS inr) v\n            WHERE l.donation_id = p_donation "
                  f"AND l.entry_kind <> '{KIND}';")
HOLDS_SQL = _once(_replace_fn(_FX.HOLDS_SQL), f"WHERE l.streamer_id = p_streamer AND {_FX.CONVERTED.format('l')}\n",
                  f"WHERE l.streamer_id = p_streamer AND {_FX.CONVERTED.format('l')} AND l.entry_kind <> '{KIND}'\n")

# ── agency commission ────────────────────────────────────────────────────────────
COMMISSION_SQL = _once(_FX.COMMISSION_SQL, "SELECT x.created_at, e.reversed_after_paise, pr.hold\n",
                       "SELECT x.created_at, x.moderation_status, e.reversed_after_paise, pr.hold\n")
_ACCRUE = "        IF NOT FOUND THEN\n            SELECT count(*) OVER () AS n, x.* INTO a FROM (\n"
COMMISSION_SQL = _once(COMMISSION_SQL, _ACCRUE, _ACCRUE.replace("            SELECT", f"""\
            IF d.moderation_status NOT IN {APPROVED} THEN
                RETURN 'not_approved';  -- Q-25: no commission on a donation that is not payable
            END IF;
            SELECT""", 1))
_STILL_HELD = (f"(SELECT COALESCE(sum(l.amount_inr_paise), 0) FROM public.ledger_entries l WHERE l.donation_id = {{}} "
               f"AND l.component = '{HELD}') <> 0")
REASON_SQL = _once(_replace_fn(_HOLDS.BLOCK_REASON_SQL), "        RETURN NULL;\n    END $$", f"""\
        -- Q-25, Q-132, after 0080's own reasons: not approved, or approved and not moved back from the held account yet
        IF NOT EXISTS (SELECT 1 FROM public.donations x WHERE x.id = p_donation AND x.moderation_status IN {APPROVED})
           OR {_STILL_HELD.format("p_donation")} THEN
            RETURN 'donation_not_approved';
        END IF;
        RETURN NULL;
    END $$""")
# the margin view: a rejected donation (or one still held) earns neither the platform nor the agency anything
MARGIN_SQL = _once(
    _FX.MARGIN_SQL, "v.g, v.gi, v.gr, v.gri, v.p, v.pi, a.amount_minor - v.kr AS k, a.amount_inr_paise - v.kri AS ki",
    "v.g, v.gi, v.gr, v.gri, v.p * w.n AS p, v.pi * w.n AS pi, (a.amount_minor - v.kr) * w.n AS k,\n"
    "                   (a.amount_inr_paise - v.kri) * w.n AS ki")
MARGIN_SQL = _once(MARGIN_SQL, "FROM public.ledger_entries l WHERE l.donation_id = a.donation_id) v\n", f"""\
FROM public.ledger_entries l WHERE l.donation_id = a.donation_id) v
            CROSS JOIN LATERAL (
                SELECT CASE WHEN (x.moderation_status = 'rejected' AND NOT public.ledger_payout_exported(x.id, now()))
                              OR {_STILL_HELD.format("x.id")} THEN 0 ELSE 1 END AS n
                FROM public.donations x WHERE x.id = a.donation_id) w
""")

# ── the held account ─────────────────────────────────────────────────────────────
SYNC_SQL = f"""
    CREATE FUNCTION public.ledger_held_sync(p_donation uuid) RETURNS text
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        d record;
        g record;
        v_reversed bigint;
        v_was_minor bigint;
        v_was_inr bigint;
        v_minor bigint;
        v_inr bigint;
        v_steps jsonb;
        v_id bigint;
    BEGIN
        IF p_donation IS NULL THEN
            RAISE EXCEPTION 'a donation is required' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        PERFORM pg_advisory_xact_lock({LOCK_SPACE}, hashtext(p_donation::text));  -- the posters' own lock
        SELECT l.streamer_id, l.currency, l.amount_minor, l.provider, l.account, l.provider_payment_id,
               l.exchange_rate_id, l.exchange_rate_inr, l.rule_digest, l.posted_at INTO g
            FROM public.ledger_entries l WHERE l.donation_id = p_donation AND l.entry_kind = 'gross_recognized';
        IF NOT FOUND THEN
            RETURN 'not_recognized';
        END IF;
        -- PAY-15's state and the moderation as they are now
        SELECT x.moderation_status, pr.hold, e.reversed_after_paise INTO d
            FROM public.donations x
            LEFT JOIN public.donation_reversals pr ON pr.donation_id = x.id
            LEFT JOIN LATERAL (
                SELECT ce.reversed_after_paise FROM public.donation_credit_events ce
                WHERE ce.donation_id = x.id AND ce.reversed_after_paise IS NOT NULL
                ORDER BY ce.id DESC LIMIT 1) e ON true
            WHERE x.id = p_donation;  -- no PAY-15 row lock (0067's rule): a change meanwhile is moved next pass
        SELECT COALESCE(sum(l.amount_minor) FILTER (WHERE l.component = '{HELD}'), 0),
               COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.component = '{HELD}'), 0),
               COALESCE(sum(l.amount_minor) FILTER (WHERE l.entry_kind = 'component_reversal'
                                                    AND l.component = 'gross'), 0)
            INTO v_was_minor, v_was_inr, v_reversed FROM public.ledger_entries l WHERE l.donation_id = p_donation;
        IF d.hold IS NOT NULL THEN
            RETURN 'pay15_hold';  -- frozen while PAY-15 holds it, as the posters
        ELSIF LEAST(GREATEST(COALESCE(d.reversed_after_paise, 0), 0), g.amount_minor) <> v_reversed THEN
            RETURN 'reversal_pending';  -- what is left is unknown until the poster has mirrored PAY-15
        ELSIF d.moderation_status = 'pending' THEN
            RETURN 'pending';  -- the figures withhold it; no entry moves (Q-132)
        ELSIF d.moderation_status = 'rejected' AND v_was_minor = 0 AND v_was_inr = 0 THEN
            IF (g.posted_at >= (SELECT min(s.changed_at) FROM {SWITCH} s WHERE s.enabled)) IS NOT TRUE THEN
                RETURN 'before_start';  -- booked before the owner started this: listed, not changed
            ELSIF public.ledger_payout_exported(p_donation, now()) THEN
                RETURN 'already_paid';  -- nothing moves by itself: listed for the owner
            END IF;
        END IF;
        -- the target per component: minus the whole net share while rejected, 0 while approved; the step is what is missing
        WITH n AS (
            SELECT l.component, max(l.agreement_id::text)::uuid AS agreement, max(l.rate_bp) AS bp,
                   sum(CASE l.entry_kind WHEN 'component_reversal' THEN -l.amount_minor WHEN '{KIND}' THEN 0
                                         ELSE l.amount_minor END) AS net_minor,
                   sum(CASE l.entry_kind WHEN 'component_reversal' THEN -l.amount_inr_paise WHEN '{KIND}' THEN 0
                                         ELSE l.amount_inr_paise END) AS net_inr,
                   COALESCE(sum(l.amount_minor) FILTER (WHERE l.entry_kind = '{KIND}'), 0) AS moved_minor,
                   COALESCE(sum(l.amount_inr_paise) FILTER (WHERE l.entry_kind = '{KIND}'), 0) AS moved_inr
            FROM public.ledger_entries l
            WHERE l.donation_id = p_donation AND l.component IN ('creator', 'platform', 'tds', 'commission')
            GROUP BY l.component),
        s AS (
            SELECT n.component, n.agreement, n.bp,
                   (CASE d.moderation_status WHEN 'rejected' THEN -n.net_minor ELSE 0 END - n.moved_minor)::bigint AS minor,
                   (CASE d.moderation_status WHEN 'rejected' THEN -n.net_inr ELSE 0 END - n.moved_inr)::bigint AS inr
            FROM n)
        SELECT -COALESCE(sum(s.minor) FILTER (WHERE s.component <> 'commission'), 0),
               -COALESCE(sum(s.inr) FILTER (WHERE s.component <> 'commission'), 0),
               jsonb_agg(to_jsonb(s)) FILTER (WHERE s.minor <> 0 OR s.inr <> 0)
            INTO v_minor, v_inr, v_steps FROM s;
        IF v_steps IS NULL THEN
            RETURN 'unchanged';
        END IF;
        INSERT INTO {MOVES} (donation_id, streamer_id, moderation_status, held_minor, held_inr_paise)
            VALUES (p_donation, g.streamer_id, d.moderation_status, v_was_minor + v_minor, v_was_inr + v_inr)
            RETURNING id INTO v_id;
        INSERT INTO public.ledger_entries (donation_id, streamer_id, entry_kind, component, currency, amount_minor,
                amount_inr_paise, provider, account, provider_payment_id, exchange_rate_id, exchange_rate_inr,
                source_version, agreement_id, rate_bp, rule_digest)
            SELECT p_donation, g.streamer_id, '{KIND}', s.component, g.currency, s.minor, s.inr, g.provider, g.account,
                   g.provider_payment_id, g.exchange_rate_id, g.exchange_rate_inr, v_id, s.agreement, s.bp, g.rule_digest
            FROM jsonb_to_recordset(v_steps) AS s(component text, agreement uuid, bp integer, minor bigint, inr bigint)
            UNION ALL
            SELECT p_donation, g.streamer_id, '{KIND}', '{HELD}', g.currency, v_minor, v_inr, g.provider, g.account,
                   g.provider_payment_id, g.exchange_rate_id, g.exchange_rate_inr, v_id, NULL, NULL, g.rule_digest
            WHERE v_minor <> 0 OR v_inr <> 0;
        RETURN CASE WHEN d.moderation_status <> 'rejected' THEN 'moved_back'
                    WHEN v_was_minor = 0 AND v_was_inr = 0 THEN 'moved_to_held' ELSE 'adjusted' END;
    END $$
"""

SETTER_SQL = f"""
    CREATE FUNCTION public.ledger_set_held_funds(p_on boolean, p_operator text, p_approval_reference text, p_reason text)
    RETURNS boolean LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF p_on IS NULL THEN
            RAISE EXCEPTION 'on or off must be given' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        INSERT INTO {SWITCH} (enabled, operator, approval_reference, reason)  -- its CHECKs refuse a blank value
        VALUES (p_on, p_operator, p_approval_reference, p_reason);
        RETURN p_on;
    END $$
"""

GATED_SQL = f"""
    CREATE FUNCTION public.ledger_held_pending_gated(p_max integer)
    RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DECLARE
        r record;
        v_out text;
        v_moved integer := 0;
        v_counts jsonb := '{{}}'::jsonb;
    BEGIN
        IF p_max IS NULL OR p_max < 1 OR p_max > 1000 THEN
            RAISE EXCEPTION 'max is between 1 and 1000' USING ERRCODE = 'invalid_parameter_value';
        END IF;
        -- the newest switch row is the state; no row = off (the migration inserts none)
        IF NOT COALESCE((SELECT s.enabled FROM {SWITCH} s ORDER BY s.id DESC LIMIT 1), false) THEN
            RETURN '{{"disabled": 0}}'::jsonb;
        END IF;
        -- shortcut: visits every rejected or once held donation per pass ('unchanged' when settled); page it if many wait
        FOR r IN SELECT l.donation_id FROM public.ledger_entries l
                 WHERE l.entry_kind = 'gross_recognized'
                   AND (EXISTS (SELECT 1 FROM public.donations x WHERE x.id = l.donation_id
                                AND x.moderation_status = 'rejected')
                        OR EXISTS (SELECT 1 FROM {MOVES} m WHERE m.donation_id = l.donation_id))
                 ORDER BY l.id
        LOOP
            v_out := public.ledger_held_sync(r.donation_id);
            v_counts := jsonb_set(v_counts, ARRAY[v_out], to_jsonb(COALESCE((v_counts ->> v_out)::integer, 0) + 1));
            v_moved := v_moved + (v_out IN ('moved_to_held', 'moved_back', 'adjusted'))::integer;
            EXIT WHEN v_moved >= p_max;
        END LOOP;
        RETURN v_counts;
    END $$
"""

# the administrators' entry list accepts the new kind as a filter
ENTRIES_SQL = _once(_FX.ENTRIES_SQL, _KINDS, _WITH_KIND)

# One entry per safeguard; the migration that brings it replaces the function without its entry.
MISSING_SQL = f"""
    CREATE FUNCTION {MISSING} RETURNS text[] LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT ARRAY['hold_history', 'refund_dispute_reconciliation', 'provider_evidence_resolution',
                     'provider_format_verified', 'funds_control', 'receipt_verification']::text[]
    $$
"""

AGENCY_MISSING_SQL = f"""
    CREATE FUNCTION {AGENCY_MISSING} RETURNS text[] LANGUAGE sql STABLE SET search_path = pg_catalog, pg_temp AS $$
        SELECT ARRAY['payee_verification_bound', 'voided_payment_kept', 'payment_evidence', 'check_before_transfer',
                     'refund_dispute_reconciliation']::text[]
    $$
"""

GUARD_SQL = f"""
    CREATE FUNCTION {GUARD} RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_missing text[] := {MISSING};
    BEGIN
        IF cardinality(v_missing) = 0 THEN
            RETURN NEW;
        END IF;  -- an unknown answer (NULL) refuses as well
        RAISE EXCEPTION 'payouts are closed: % needs %', TG_TABLE_NAME, COALESCE(array_to_string(v_missing, ', '), 'a known list')
            USING ERRCODE = 'HC123';
    END $$
"""

AGENCY_GUARD_SQL = f"""
    CREATE FUNCTION {AGENCY_GUARD} RETURNS trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    DECLARE v_missing text[];
    BEGIN
        IF TG_TABLE_NAME = 'agency_finance_switches' THEN  -- off is always possible, and the other switch is not a payment
            IF NEW.switch = 'eligibility' OR NOT NEW.enabled THEN
                RETURN NEW;
            END IF;
        END IF;
        v_missing := {AGENCY_MISSING};
        IF cardinality(v_missing) = 0 THEN
            RETURN NEW;
        END IF;  -- an unknown answer (NULL) refuses as well
        RAISE EXCEPTION 'agency payments are closed: % needs %', TG_TABLE_NAME,
            COALESCE(array_to_string(v_missing, ', '), 'a known list') USING ERRCODE = 'HC123';
    END $$
"""

# after the triggers exist: their locks keep a concurrent writer out, and this statement sees what was committed before
OPEN_CHECK_SQL = """
    DO $$
    BEGIN
        IF EXISTS (SELECT 1 FROM public.payment_payout_clearances c WHERE c.valid_until >= clock_timestamp()) THEN
            RAISE EXCEPTION '0123 stopped: a payout clearance is still valid (at most 7 days); upgrade after it has expired';
        ELSIF public.agency_finance_switch_on('payments') THEN
            RAISE EXCEPTION '0123 stopped: the agency payment switch is on; record it as off first';
        END IF;
    END $$
"""

SELF_CHECK_SQL = f"""
    DO $$
    DECLARE
        g text;
        t text;
        bad text[] := ARRAY[]::text[];
    BEGIN
        FOREACH g IN ARRAY ARRAY[{_FX.ROLES_SQL}] LOOP
            IF has_table_privilege(g, '{SWITCH}', 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER') THEN
                bad := bad || format('%s on the switch', g);
            END IF;
            IF has_function_privilege(g, '{GATED}', 'EXECUTE') <> (g = '{POSTER}') THEN
                bad := bad || format('%s EXECUTE the gated walker', g);
            END IF;
            FOREACH t IN ARRAY ARRAY['{MOVES}', '{INCLUDED}'] LOOP
                IF has_table_privilege(g, t, 'INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                   OR has_table_privilege(g, t, 'SELECT') <> (g = '{READER}') THEN
                    bad := bad || format('%s on %s', g, t);
                END IF;
            END LOOP;
            FOREACH t IN ARRAY ARRAY['{PAID}', '{DONATIONS}'] LOOP
                IF has_function_privilege(g, t, 'EXECUTE') <> (g = '{READER}') THEN
                    bad := bad || format('%s EXECUTE %s', g, t);
                END IF;
            END LOOP;
            FOREACH t IN ARRAY ARRAY['{SYNC}', '{SETTER}', '{_FX.APPLY}', '{_FX.HOLDS}', '{MISSING}', '{GUARD}',
                                     '{AGENCY_MISSING}', '{AGENCY_GUARD}'] LOOP
                IF has_function_privilege(g, t, 'EXECUTE') THEN
                    bad := bad || format('%s EXECUTE %s', g, t);
                END IF;
            END LOOP;
        END LOOP;
        IF cardinality(bad) > 0 THEN
            RAISE EXCEPTION '0123 stopped: %', array_to_string(bad, '; ');
        END IF;
    END $$
"""


def upgrade() -> None:
    for sql in TABLE_SQL:
        op.execute(sql)
    # false for every existing instruction: which donations it included was never recorded, and is not filled in
    op.execute("ALTER TABLE public.ledger_payout_instructions "
               "ADD COLUMN donations_recorded boolean NOT NULL DEFAULT false")
    for table in TABLES:
        name = table.removeprefix("public.")
        op.execute(f"CREATE TRIGGER {name}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   "FOR EACH ROW EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"CREATE TRIGGER {name}_append_only_truncate BEFORE TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.ledger_entries_append_only()")
        op.execute(f"REVOKE ALL ON {table} FROM {EVERYONE}")  # 0007's default privileges
        if table != SWITCH:
            op.execute(f"GRANT SELECT ON {table} TO {READER}")
    for table in FENCED:
        name = table.removeprefix("public.")
        op.execute(f"CREATE TRIGGER {name}_payout_fence AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table} "
                   "FOR EACH STATEMENT EXECUTE FUNCTION public.payout_source_fence()")
    for name, after in CHECKS:
        if name in _BEFORE:
            op.execute(f"ALTER TABLE public.ledger_entries DROP CONSTRAINT {name}")
        op.execute(f"ALTER TABLE public.ledger_entries ADD CONSTRAINT {name} CHECK ({after})")
    for sql in (PAID_SQL, DONATIONS_SQL, FIGURES_SQL, BUILD_SQL, PROBLEM_SQL, APPLY_SQL, HOLDS_SQL, COMMISSION_SQL,
                REASON_SQL, MARGIN_SQL, ENTRIES_SQL, SYNC_SQL, SETTER_SQL, GATED_SQL, MISSING_SQL, AGENCY_MISSING_SQL, GUARD_SQL,
                AGENCY_GUARD_SQL):  # a replaced function keeps its owner and grants
        op.execute(sql)
    op.execute(f"REVOKE ALL ON FUNCTION {PAID}, {DONATIONS}, {SYNC}, {SETTER}, {GATED}, {MISSING}, {AGENCY_MISSING}, {GUARD}, "
               f"{AGENCY_GUARD} FROM {EVERYONE}")
    # 0106's trigger functions as they are: app.payments.verify compares them from here on, so their rights are stated here
    op.execute("REVOKE ALL ON FUNCTION public.agency_invoice_payment_correction_guard(), "
               "public.agency_invoice_payment_reference_claim(), public.agency_invoice_payment_reference_release() "
               f"FROM {EVERYONE}")
    op.execute(f"GRANT EXECUTE ON FUNCTION {PAID}, {DONATIONS} TO {READER}")  # the figures run with their caller's rights
    op.execute(f"GRANT EXECUTE ON FUNCTION {GATED} TO {POSTER}")
    for table, guard in SAFEGUARDED.items():
        op.execute(f"CREATE TRIGGER {table.removeprefix('public.')}_safeguard BEFORE INSERT ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {guard}")
    op.execute(OPEN_CHECK_SQL)
    op.execute(SELF_CHECK_SQL)


def downgrade() -> None:
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {MOVES}) OR EXISTS (SELECT 1 FROM {SWITCH}) OR EXISTS (SELECT 1 FROM {INCLUDED}) THEN
                RAISE EXCEPTION 'downgrade of 0123 refused: held funds, a switch change or the donations of a payout '
                                'instruction are recorded (rollback of a deployed ledger is a restore; the operational '
                                'stop is the switch)';
            END IF;
        END $$
    """)
    for table in SAFEGUARDED:
        op.execute(f"DROP TRIGGER {table.removeprefix('public.')}_safeguard ON {table}")
    op.execute(f"DROP FUNCTION {GUARD}, {AGENCY_GUARD}, {MISSING}, {AGENCY_MISSING}")
    op.execute(f"DROP FUNCTION {GATED}, {SETTER}, {SYNC}")
    for sql in (_FX.FIGURES_SQL, _FX.BUILD_SQL, _EXPORT.PROBLEM_SQL, _FX.APPLY_SQL, _FX.HOLDS_SQL, _FX.COMMISSION_SQL,
                _HOLDS.BLOCK_REASON_SQL, _FX.MARGIN_SQL, _FX.ENTRIES_SQL):
        op.execute(_replace_fn(sql))
    op.execute(f"DROP FUNCTION {DONATIONS}, {PAID}")
    for table in FENCED[1:]:
        op.execute(f"DROP TRIGGER {table.removeprefix('public.')}_payout_fence ON {table}")
    for name, _ in reversed(CHECKS):
        op.execute(f"ALTER TABLE public.ledger_entries DROP CONSTRAINT {name}")
        if name in _BEFORE:
            op.execute(f"ALTER TABLE public.ledger_entries ADD CONSTRAINT {name} CHECK ({_BEFORE[name]})")
    op.execute("ALTER TABLE public.ledger_payout_instructions DROP COLUMN donations_recorded")
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE {table}")
