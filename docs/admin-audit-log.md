# Admin audit log

`GET /api/v1/admin/audit` (administrators only) lists recorded changes, newest first. The admin site shows it under
Operations, "Audit log". It only reads, over the history tables (`app/admin/audit_log.py`).

- **Filters:** `area`, `action`, `actor_id`, `subject_id`, `date_from`, `date_to` (not included), `limit`, `offset`.
  Without dates: the last 30 days. At most a year. There is no text search, and none by email, name or payment id.
- **Fields:** a fixed list. A new table column never appears by itself, and an extra one fails the request.
- **`actor_type`:** `account` (with `actor_id`), `agency`, `moderator` (a Telegram or Discord moderator), `operator`
  (a server command), `automatic`, or `unknown`. `unknown` means the row does not say. Since migration 0114 a deleted
  account stays named by its id; before, deleting it emptied the column.
- **Agencies:** an agency's id also finds its partnerships and invoices.
- **`accounts_since`:** from when the `accounts` area is complete. Earlier account changes are only in the server log.
- **Never returned:** notes and reasons (only `has_note`), names, email addresses, KYC results, payment ids.

## Areas

| Area | Tables |
|---|---|
| `creators` | `creator_status_events` (`onboarding_activations` only marks the automatic ones); `streamer_name_changes`, only those by an administrator, without the names |
| `applications` | `application_events` |
| `kyc` | `kyc_enforcement_events`; `kyc_events`, only administrator refreshes; `kyc_payout_holds`, only those an administrator cleared; `kyc_account_events`, without the provider account |
| `moderation` | `moderation_actions` |
| `agencies` | `agency_application_events`, `agency_status_events`, `agency_affiliation_events`, `agency_invoice_events`, `agency_invoice_thresholds`, `agency_commission_rates`, `agency_for_cause_holds`, `agency_for_cause_decisions`, `agency_commission_loss_approvals`, `agency_commission_hold_lifts`, `agency_margin_cost_inputs`, `agency_owner_invites` (who invited, never the address) |
| `payments` | `payment_accounting_events`; `system_alerts`, only resolved captures |
| `accounts` | `admin_account_events` (migration 0114) |
| `operations` | closed tables, through `admin_closed_history()`: refund confirmations, settlement imports, receipts and sync requests, payout rules, creator fee changes, payment recovery, payment security, evidence and Stripe findings, identity match decisions, the auto-activation switch, passkey approvals, withdrawals, recoveries and enforcement |

## Account changes (migration 0114)

- **Recorded:** role, active status and linked creator; email changes; ended sessions; withdrawn invitations; new
  creators; creator ownership; soundboard access; partner keys created and withdrawn. `from_status` and `to_status` show
  the role and the active status; `creator_link_changed` marks another linked creator. No name and no email address.
- **One transaction:** `app/admin/account_history.py` writes the record together with the change. If it cannot, the
  change fails. A refused or unchanged request writes nothing.
- **Who:** with a passkey grant, the grant's administrator, whatever the API says (`proof` is `passkey`). Without one, the
  caller's live session must belong to an active administrator (`session`); a taken-over API could still name another
  signed-in administrator. Ending sessions and withdrawing invitations or keys need no passkey (owner, Q-75).
- **Append-only:** no runtime role may insert, change or delete a row, and a trigger refuses it to the table's owner too.
  There is no function or route for it. The database owner (the operator) can still disable the trigger.
- **Retention:** no automatic deletion. A shorter time needs an owner decision.
- **Privacy:** ids, codes, times and counts only. After an account is deleted its id stays and names nobody in the live
  database; a backup may hold the name until it expires.

## What it does not show

- **Closed tables:** only the time, what happened and who. Never the amount, the payment, the reason or the decision.
  `hyperchat_app` still cannot read them.
- **Left out on purpose:** the payout steps (batch events, exports, voids, approval rule, clearances), until the owner has
  a sign-in of their own; payment integrity and credit events (provider data, nobody's decision); a creator's own PAN and
  legal acceptances.
- **Account invitations** (`user_invites`): who invited is not listed here; only withdrawing one is.
  The invitation itself keeps the administrator's id after that account is deleted (migration 0114).
