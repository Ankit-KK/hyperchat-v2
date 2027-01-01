"""The admin audit log (18.11): one read-only list over the history tables hyperchat_app can read, and, for the closed
ones, what admin_closed_history() (0114, 0156) returns: a time, an action code, who and, for the sync switch, the proof.

Every arm names the same columns, so a new table column never appears by itself. Never selected: notes and reasons (free
text; only whether one exists), names, email addresses, KYC results and provider payment ids. What no history table
records (docs/admin-audit-log.md) is not here.
"""

from datetime import datetime

from psycopg.rows import dict_row

FIELDS = ("created_at", "area", "action", "actor_type", "actor_id", "subject_type", "subject_id", "from_status",
          "to_status", "has_note")  # and `proof`, read for the page only
AREAS = ("creators", "applications", "kyc", "moderation", "agencies", "payments", "accounts", "operations")


def _arm(area: str, table: str, *, action: str, subject: str, subject_id: str, at: str = "t.created_at",
         actor_id: str = "NULL::uuid", actor: str = "", agency: str = "NULL::uuid", before: str = "NULL",
         after: str = "NULL", note: str = "false", where: str = "true", join: str = "",
         row_id: str = "t.id::text", proof: str = "NULL") -> str:
    """One table. `subject`: a SQL expression. `actor`: how a row without an account id is labelled. It defaults to
    'unknown', because before 0114 deleting an account also emptied the column: only what the row itself proves is
    called automatic. `proof`: the row's own word on how its account was established; without it, search() asks
    admin_record_proof() (0136)."""
    label = f"CASE WHEN {actor_id} IS NOT NULL THEN 'account' {actor} ELSE 'unknown' END"
    return (f"SELECT {row_id} AS row_id, {at} AS created_at, '{area}' AS area, {action} AS action, "
            f"{label} AS actor_type, {actor_id} AS actor_id, {subject} AS subject_type, {subject_id} AS subject_id, "
            f"{before}::text AS from_status, {after}::text AS to_status, {note} AS has_note, {agency} AS agency_id, "
            f"'{table.partition('(')[0]}' AS source, {proof}::text AS proof "
            f"FROM public.{table} t {join} WHERE {where}")


_OPERATOR = "WHEN true THEN 'operator'"
_HAS_NOTE = "t.note IS NOT NULL"
_AFFILIATION = "JOIN public.agency_affiliations f ON f.id = t.affiliation_id"
_AUTO_ACTIVATED = "EXISTS (SELECT 1 FROM public.onboarding_activations o WHERE o.status_event_id = t.id)"
_ACTIVE = "CASE t.{}_active WHEN true THEN 'active' WHEN false THEN 'inactive' END"
_SYNC_SWITCH = "t.action ~ '^settlement_sync_switch_'"  # 0156: the code ends in the new state
_RESOLVED = "t.context->>'kind' = 'captured_without_donation_resolved'"

_ARMS = (
    _arm("creators", "creator_status_events", action="t.action", subject="'creator'", subject_id="t.streamer_id",
         actor_id="t.actor_user_id", actor=f"WHEN {_AUTO_ACTIVATED} THEN 'automatic'", before="t.from_status",
         after="t.to_status", note=f"(t.reason IS NOT NULL AND NOT {_AUTO_ACTIVATED})"),
    _arm("creators", "creator_classification_events", action="'creator_classified'", subject="'creator'",  # 0110
         subject_id="t.streamer_id", actor_id="t.actor_user_id", before="t.previous", after="t.classification",
         note="t.reason IS NOT NULL"),
    _arm("creators", "streamer_name_changes", action="'name_changed'", subject="'creator'", subject_id="t.streamer_id",
         actor_id="t.actor_user_id", where="t.actor_via = 'admin'"),  # never the names
    # 0038 writes the note 'auto' on an automatic invitation; 0078 refuses an agency invitation by itself
    _arm("applications", "application_events", action="t.action", subject="'application'", subject_id="t.signup_id",
         actor_id="t.actor_user_id", note=f"({_HAS_NOTE} AND t.note <> 'auto')",
         actor="WHEN t.note = 'auto' OR t.note LIKE 'agency invitation: %%' THEN 'automatic'"),
    _arm("kyc", "kyc_enforcement_events", action="t.action", subject="'creator'", subject_id="t.streamer_id",
         actor_id="t.actor_user_id", note="t.detail IS NOT NULL",  # no foreign key on the actor: empty means none
         actor="WHEN t.operator IS NOT NULL THEN 'operator' WHEN true THEN 'automatic'"),
    _arm("kyc", "kyc_events", action="'kyc_refreshed'", subject="'account'", subject_id="t.user_id",
         actor_id="t.actor_user_id", where="t.action = 'admin_refresh'"),  # never the KYC status it found
    _arm("kyc", "kyc_account_events", action="'provider_' || t.action", subject="'platform'", subject_id="NULL::uuid",
         actor=_OPERATOR, note="t.reason IS NOT NULL"),  # never the provider account's name
    _arm("kyc", "kyc_payout_holds", action="'payout_hold_cleared'", subject="'account'", subject_id="t.user_id",
         at="t.cleared_at", actor_id="t.cleared_by", note="t.clear_note IS NOT NULL",
         where="t.cleared_reason = 'admin'"),
    _arm("moderation", "moderation_actions", action="t.action_type", subject="'creator'", subject_id="t.streamer_id",
         actor_id="t.actor_user_id", before="t.previous_status", after="t.new_status", note="t.notes IS NOT NULL",
         actor="WHEN t.action_source IN ('telegram', 'discord') THEN 'moderator' "
               "WHEN t.action_source = 'system' THEN 'automatic'"),
    _arm("agencies", "agency_application_events", action="'application_' || t.action", subject="'agency_application'",
         subject_id="t.application_id", actor_id="t.actor_user_id", agency="t.agency_id", note=_HAS_NOTE),
    _arm("agencies", "agency_status_events", action="'agency_' || t.action", subject="'agency'",
         subject_id="t.agency_id", actor_id="t.actor_user_id", agency="t.agency_id", before="t.previous_status",
         note=_HAS_NOTE),
    _arm("agencies", "agency_classification_events", action="'agency_classified'", subject="'agency'",  # 0108
         subject_id="t.agency_id", actor_id="t.actor_user_id", agency="t.agency_id", before="t.previous",
         after="t.classification", note="t.reason IS NOT NULL"),
    # never the verified details or the evidence (0104)
    _arm("agencies", "agency_payee_verifications", action="'payee_' || t.action", subject="'agency'",
         subject_id="t.agency_id", at="t.verified_at", actor_id="t.verified_by", agency="t.agency_id",
         note="t.reason IS NOT NULL"),
    _arm("agencies", "agency_owner_invites", action="'owner_invited'", subject="'agency'", subject_id="t.agency_id",
         actor_id="t.invited_by", agency="t.agency_id"),  # never the address
    _arm("agencies", "agency_affiliation_events", action="'affiliation_' || t.action", subject="'affiliation'",
         subject_id="t.affiliation_id", actor_id="t.actor_user_id", agency="f.agency_id", join=_AFFILIATION,
         actor="WHEN t.action = 'created' THEN 'automatic'",  # its note is the identity check's verdict: not shown
         note=f"({_HAS_NOTE} AND t.action <> 'created')"),
    # 0120: a decided request (the approval also ends the partnership: agency_affiliation_events says so too)
    _arm("agencies", "agency_termination_requests", action="'termination_request_' || t.state", subject="'affiliation'",
         subject_id="t.affiliation_id", at="t.closed_at", actor_id="t.closed_by_user_id", agency="f.agency_id",
         note="t.decision_note IS NOT NULL", join=_AFFILIATION, where="t.state IN ('approved', 'refused')"),
    _arm("agencies", "agency_invoice_events", action="'invoice_' || t.action", subject="'invoice'",
         subject_id="t.invoice_id", actor_id="t.actor_user_id", agency="i.agency_id", before="t.from_state",
         after="t.to_state", note=_HAS_NOTE, actor="WHEN t.actor_account_id IS NOT NULL THEN 'agency'",
         join="JOIN public.agency_invoices i ON i.id = t.invoice_id"),
    _arm("agencies", "agency_invoice_thresholds", action="'invoice_threshold_set'", subject="'agency'",
         subject_id="t.agency_id", actor_id="t.set_by", agency="t.agency_id", note="t.reason IS NOT NULL"),
    _arm("agencies", "agency_commission_rates", action="'commission_rate_set'", subject="'affiliation'",
         subject_id="t.affiliation_id", actor_id="t.set_by", agency="t.agency_id", note="t.reason IS NOT NULL"),
    _arm("agencies", "agency_for_cause_holds", action="'for_cause_hold_opened'", subject="'agency'",
         subject_id="t.agency_id", agency="t.agency_id", note=_HAS_NOTE,
         actor="WHEN t.opened_by = 'owner' THEN 'operator' WHEN true THEN 'automatic'"),
    _arm("agencies", "agency_for_cause_decisions", action="'for_cause_' || t.decision", subject="'agency'",
         subject_id="h.agency_id", agency="h.agency_id", actor=_OPERATOR, note=_HAS_NOTE,
         join="JOIN public.agency_for_cause_holds h ON h.id = t.hold_id"),
    _arm("agencies", "agency_commission_loss_approvals", action="'commission_loss_approved'", subject="'affiliation'",
         subject_id="t.affiliation_id", agency="f.agency_id", actor=_OPERATOR, note=_HAS_NOTE, join=_AFFILIATION),
    _arm("agencies", "agency_commission_hold_lifts", action="'commission_hold_lifted'", subject="'agency'",
         subject_id="t.agency_id", agency="t.agency_id", actor=_OPERATOR, note=_HAS_NOTE,
         actor_id="r.actor_user_id",  # an administrator's release (0113); without its row, the owner's
         join="LEFT JOIN public.agency_commission_releases r ON r.lift_id = t.id"),
    _arm("agencies", "agency_margin_cost_inputs", action="'margin_cost_recorded'", subject="'platform'",
         subject_id="NULL::uuid", actor=_OPERATOR, note="t.evidence IS NOT NULL"),
    _arm("payments", "payment_accounting_events", action="'accounting_changed'", subject="'platform'",
         subject_id="NULL::uuid", actor=_OPERATOR, note="t.reason IS NOT NULL",
         before="concat_ws('/', t.from_state, t.from_mode, t.from_stripe_mode)",
         after="concat_ws('/', t.to_state, t.to_mode, t.to_stripe_mode)"),
    # the payment id stays out. CASE: an actor filter may be evaluated before WHERE, on other kinds' contexts
    _arm("payments", "system_alerts", action="'capture_resolved'", subject="'payment'", subject_id="NULL::uuid",
         actor_id=f"(CASE WHEN {_RESOLVED} THEN t.context->>'actor_user_id' END)::uuid", where=_RESOLVED),
    _arm("payments", "payment_owner_reversal_records", action="'reversal_recorded'", subject="'donation'",  # 0157
         subject_id="t.donation_id", at="t.recorded_at", actor_id="t.actor_user_id", note="true"),
    # 9159: what a "closed" dispute meant, by two people. The guards refuse a row without that person's passkey
    _arm("payments", "provider_case_reports", action="t.statement || '_reported'", subject="'donation'",
         subject_id="t.donation_id", at="t.recorded_at", actor_id="t.actor_user_id", note="true", proof="'passkey'"),
    _arm("payments", "provider_case_answers", action="r.statement || '_' || t.answer", subject="'donation'",
         subject_id="r.donation_id", at="t.recorded_at", actor_id="t.actor_user_id", note="true", proof="'passkey'",
         join="JOIN public.provider_case_reports r ON r.id = t.report_id"),
    # 0114. `agency` is the second id the subject filter also matches: the linked creator, the new or the previous owner
    _arm("accounts", "admin_account_events", action="t.action", subject="COALESCE(t.subject_type, 'platform')",
         subject_id="t.subject_id", actor_id="t.actor_user_id", agency="t.related_id",
         actor="WHEN t.proof = 'operator' THEN 'operator' WHEN true THEN 'automatic'", proof="t.proof",
         before=f"NULLIF(concat_ws('/', t.old_role, {_ACTIVE.format('old')}), '')",
         after=f"NULLIF(concat_ws('/', t.new_role, {_ACTIVE.format('new')}, "
               "CASE WHEN 'streamer_id' = ANY (t.changed_fields) THEN 'creator_link_changed' END), '')"),
    # an application's invitation is already in `applications`; never the address
    _arm("accounts", "user_invites", action="'invitation_sent'", subject="'invitation'", subject_id="t.id",
         actor_id="t.invited_by", agency="t.streamer_id", after="t.role", where="t.signup_id IS NULL"),
    _arm("operations", "admin_closed_history(%(since)s, %(until)s)", row_id="''", proof="t.proof",
         action=f"CASE WHEN {_SYNC_SWITCH} THEN regexp_replace(t.action, '_(on|off)$', '') ELSE t.action END",
         after=f"CASE WHEN {_SYNC_SWITCH} THEN substring(t.action FROM '_(on|off)$') END",
         note=_SYNC_SWITCH,  # a switch always has a reason (its table's CHECK)
         subject="CASE WHEN t.creator_id IS NULL THEN 'platform' ELSE 'creator' END", subject_id="t.creator_id",
         actor_id="t.actor_user_id", actor="WHEN true THEN t.actor_type"),
)
_EVENTS = "(" + " UNION ALL ".join(_ARMS) + ") e"


async def search(connection_factory, *, since: datetime, until: datetime, area: str | None, action: str | None,
                 actor: str | None, subject: str | None, limit: int, offset: int) -> tuple[list[dict], int]:
    """Events from `since` up to (not including) `until`, newest first. `subject` is the row's own subject or, for an
    agency, everything recorded under that agency."""
    where = ["e.created_at >= %(since)s", "e.created_at < %(until)s"]
    for value, condition in ((area, "e.area = %(area)s"), (action, "e.action = %(action)s"),
                             (actor, "e.actor_id = %(actor)s"),
                             (subject, "(e.subject_id = %(subject)s OR e.agency_id = %(subject)s)")):
        if value is not None:
            where.append(condition)
    params = {"since": since, "until": until, "area": area, "action": action, "actor": actor, "subject": subject,
              "limit": limit, "offset": offset}
    source = f"FROM {_EVENTS} WHERE {' AND '.join(where)}"
    async with connection_factory() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(f"SELECT count(*) AS n {source}", params)
        total = (await cur.fetchone())["n"]
        order = "ORDER BY {0}.created_at DESC, {0}.area, {0}.action, {0}.row_id"
        await cur.execute(f"SELECT {', '.join('p.' + f for f in FIELDS)}, CASE WHEN p.actor_type = 'account' THEN "
                          "COALESCE(p.proof, public.admin_record_proof(p.source, p.row_id)) WHEN p.actor_type = 'operator' THEN p.proof END AS proof "
                          f"FROM (SELECT e.* {source} {order.format('e')} LIMIT %(limit)s OFFSET %(offset)s) p "
                          f"{order.format('p')}", params)
        return await cur.fetchall(), total


async def accounts_since(connection_factory) -> datetime:
    """From when the `accounts` area is complete: migration 0114's own first row."""
    async with connection_factory() as conn, conn.cursor() as cur:
        await cur.execute("SELECT created_at FROM public.admin_account_events WHERE action = 'recording_started'")
        return (await cur.fetchone())[0]
