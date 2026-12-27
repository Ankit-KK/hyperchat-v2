"""The agency's agreements view (Partner Program 11.13; PDP v2.0 section 4.2 "Agreements": the private creator-specific
approved commission percentage, effective dates, terms and acceptance evidence). Read only, no migration.

Per partnership that took effect or may still (not one waiting for an administrator's review or refused: those never
carried an agreement and showing them would say something about another person): the creator, the partnership state,
the agreement the creator accepted (its version, the SHA-256 of the exact text shown, and when) and the commission rate:
the one in force now and the full schedule of the rates an administrator approved with their start dates. The text of an
agreement is the document at that version and hash; the database stores the two, not the text.

Never in it: the margin, cost, ceiling, any loss approval, the administrator or their reason (all admin-only), nor any
donation or commission amount (CR-20: an agency reads aggregates, never a creator's earnings).
"""

from app.agency.roster import DISPLAY_NAME, PARTNERSHIP, PARTNERSHIP_FROM

# The rate in force now: the newest started one while the partnership has not ended (0070's rule: none after the end).
CURRENT_RATE = """(SELECT r.rate_bp FROM public.agency_commission_rates r
                   WHERE r.affiliation_id = f.id AND r.effective_from <= now()
                     AND (f.terminated_at IS NULL OR now() < f.terminated_at)
                   ORDER BY r.effective_from DESC LIMIT 1)"""
SCHEDULE = """coalesce((SELECT jsonb_agg(jsonb_build_object('rate_bp', r.rate_bp, 'effective_from', r.effective_from)
                                        ORDER BY r.effective_from)
                        FROM public.agency_commission_rates r WHERE r.affiliation_id = f.id), '[]'::jsonb)"""
VISIBLE = "f.state NOT IN ('needs_admin_review', 'refused')"
AGREEMENTS_SQL = f"""
    SELECT i.id::text AS invitation_id, {DISPLAY_NAME} AS display_name, {PARTNERSHIP} AS partnership,
           f.agreement_version, f.agreement_sha256, f.accepted_at, f.terminated_at AS ended_at,
           {CURRENT_RATE} AS current_rate_bp, {SCHEDULE} AS schedule
    {PARTNERSHIP_FROM}
    WHERE f.agency_id = %s AND {VISIBLE} ORDER BY f.accepted_at DESC, f.id LIMIT %s OFFSET %s
"""
COUNT_SQL = f"SELECT count(*) FROM public.agency_affiliations f WHERE f.agency_id = %s AND {VISIBLE}"


def agreement_view(row: dict) -> dict:
    iso = lambda v: v.isoformat() if hasattr(v, "isoformat") else v  # noqa: E731
    return {
        "invitation_id": row["invitation_id"], "display_name": row["display_name"], "partnership": row["partnership"],
        "agreement": {"version": row["agreement_version"], "sha256": row["agreement_sha256"],
                      "accepted_at": iso(row["accepted_at"])},
        "rate": {"current_bp": row["current_rate_bp"],
                 "schedule": [{"rate_bp": s["rate_bp"], "effective_from": s["effective_from"]} for s in row["schedule"]]},
        "ended_at": iso(row["ended_at"]),
    }
