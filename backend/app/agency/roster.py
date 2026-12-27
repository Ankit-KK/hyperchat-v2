"""The agency's creator roster (Partner Program 11.12; PDP v2.0 section 4.2 "Creators": name, onboarding state,
affiliation state, invitation history; no creator donation totals). Read only, no migration.

An agency sees only its OWN partnerships, counted and listed in SQL by the session's agency. What it never sees (CR-02,
CR-07..CR-11, CR-20): a donation or any money figure, a KYC detail, the reason a partnership was refused or ended, a
match result, or the identity of an existing creator: a partnership still waiting for review (an ambiguous match) or
refused (an exact match) shows no name and no onboarding state, only the coarse partnership status.
"""

# One definition of the agency-facing statuses, shared with the agreements view (11.13).
# partnership: the invitation list's words ("pending" for both review stages, "closed" for a refusal, as the dashboard).
PARTNERSHIP = """CASE f.state WHEN 'needs_admin_review' THEN 'pending' WHEN 'pending_identity' THEN 'pending'
                          WHEN 'refused' THEN 'closed' WHEN 'active' THEN 'active' WHEN 'terminated' THEN 'terminated'
                          ELSE 'closed' END"""
# A person is named (and their onboarding shown) only when no existing creator's identity could be behind the row.
HIDDEN = "f.state IN ('needs_admin_review', 'refused')"
DISPLAY_NAME = f"CASE WHEN {HIDDEN} THEN NULL ELSE coalesce(st.streamer_name, s.name) END"
# onboarding: applied (waiting for HyperChat's review), declined, onboarding (approved, not live yet), active, inactive
# (anything else: no reason is given).
ONBOARDING = f"""CASE WHEN {HIDDEN} THEN NULL
                      WHEN s.streamer_id IS NULL THEN CASE s.review_status WHEN 'rejected' THEN 'declined' ELSE 'applied' END
                      WHEN st.status = 'active' THEN 'active' WHEN st.status = 'pending' THEN 'onboarding'
                      ELSE 'inactive' END"""
PARTNERSHIP_FROM = """
    FROM public.agency_affiliations f JOIN public.agency_invitations i ON i.id = f.invitation_id
    JOIN public.user_signups s ON s.id = f.signup_id LEFT JOIN public.streamers st ON st.id = s.streamer_id
"""
ROSTER_SQL = f"""
    SELECT i.id::text AS invitation_id, {DISPLAY_NAME} AS display_name, {ONBOARDING} AS onboarding,
           {PARTNERSHIP} AS partnership, f.accepted_at AS joined_at, f.terminated_at AS ended_at
    {PARTNERSHIP_FROM}
    WHERE f.agency_id = %s ORDER BY f.accepted_at DESC, f.id LIMIT %s OFFSET %s
"""
COUNT_SQL = "SELECT count(*) FROM public.agency_affiliations WHERE agency_id = %s"
FIELDS = {"invitation_id", "display_name", "onboarding", "partnership", "joined_at", "ended_at"}
