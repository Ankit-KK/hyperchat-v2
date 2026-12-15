# Admin audit log

`GET /api/v1/admin/audit` (administrators only) lists recorded changes, newest first. The admin site shows it under
Operations, "Audit log". It only reads, over history tables that already exist (`app/admin/audit_log.py`).

- **Filters:** `area`, `action`, `actor_id`, `subject_id`, `date_from`, `date_to` (not included), `limit`, `offset`.
  Without dates: the last 30 days. At most a year. There is no text search, and none by email, name or payment id.
- **Fields:** a fixed list. A new table column never appears by itself, and an extra one fails the request.
- **`actor_type`:** `account` (with `actor_id`), `agency`, `moderator` (a Telegram or Discord moderator), `operator`
  (a server command), `automatic`, or `unknown`. `unknown` means the row does not say: deleting an account also empties
  its column, so only a row that proves it is called automatic.
- **Agencies:** an agency's id also finds its partnerships and invoices.
- **Never returned:** notes and reasons (only `has_note`), names, email addresses, KYC results, payment ids.

## Areas

| Area | Tables |
|---|---|
| `creators` | `creator_status_events` (`onboarding_activations` only marks the automatic ones), `creator_classification_events` |
| `applications` | `application_events` |
| `kyc` | `kyc_enforcement_events`; `kyc_events`, only administrator refreshes; `kyc_payout_holds`, only those an administrator cleared |
| `moderation` | `moderation_actions` |
| `agencies` | `agency_application_events`, `agency_status_events`, `agency_classification_events`, `agency_affiliation_events`, `agency_invoice_events`, `agency_invoice_thresholds`, `agency_commission_rates`, `agency_for_cause_holds`, `agency_for_cause_decisions`, `agency_commission_loss_approvals`, `agency_commission_hold_lifts`, `agency_margin_cost_inputs` |
| `payments` | `payment_accounting_events`; `system_alerts`, only resolved captures |

## What it does not show

- **No table names the administrator** for: role, active status, linked creator or email changes; revoked sessions and
  invitations; new creators; partner API keys; creator ownership; soundboard access. The server log has them.
- **Recorded, but `hyperchat_app` cannot read the table:** refund confirmations, identity match decisions, settlement
  imports, passkey and step-up events, onboarding settings, payment recovery.
- **Left out on purpose:** payout batch events, until the owner has a sign-in of their own.
