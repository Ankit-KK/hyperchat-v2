# Admin audit log

`GET /api/v1/admin/audit` (administrators only) lists recorded changes, newest first. The admin site shows it under
Operations, "Audit log". It only reads, over the history tables (`app/admin/audit_log.py`).

- **Filters:** `area`, `action`, `actor_id`, `subject_id`, `date_from`, `date_to` (not included), `limit`, `offset`.
  Without dates: the last 30 days. At most a year. There is no text search, and none by email, name or payment id.
- **Fields:** a fixed list. A new table column never appears by itself, and an extra one fails the request.
- **`actor_type`:** `account` (with `actor_id`), `agency`, `moderator` (a Telegram or Discord moderator), `operator`
  (a server command), `automatic`, or `unknown`. `unknown` means the row does not say. Since migration 0114 a deleted
  account stays named by its id; before, deleting it emptied the column.
- **`proof`:** how the database knows who did it: `passkey` (the user of the approval that was used up for this change),
  `session` (a signed-in administrator the API named) or `operator`. Empty: the list does not state it. Only account
  changes and the settlement sync switch state it. It says nothing about who held the passkey or the session.
- **Agencies:** an agency's id also finds its partnerships and invoices.
- **`accounts_since`:** from when the `accounts` area is complete. Earlier account changes are only in the server log,
  except invitations and Google links.
- **Never returned:** notes and reasons (only `has_note`), names, email addresses, KYC results, payment ids.

## Areas

| Area | Tables |
|---|---|
| `creators` | `creator_status_events` (`onboarding_activations` only marks the automatic ones), `creator_classification_events`; `streamer_name_changes`, only those by an administrator, without the names |
| `applications` | `application_events` |
| `kyc` | `kyc_enforcement_events`; `kyc_events`, only administrator refreshes; `kyc_payout_holds`, only those an administrator cleared; `kyc_account_events`, without the provider account |
| `moderation` | `moderation_actions` |
| `agencies` | `agency_application_events`, `agency_status_events`, `agency_classification_events`, `agency_payee_verifications` (only that an agency was verified or its verification withdrawn), `agency_affiliation_events`, `agency_invoice_events`, `agency_invoice_thresholds`, `agency_commission_rates`, `agency_for_cause_holds`, `agency_for_cause_decisions`, `agency_commission_loss_approvals`, `agency_commission_hold_lifts`, `agency_termination_requests` (a decided request: approved or refused, never an open one or its note), `agency_margin_cost_inputs`, `agency_owner_invites` (who invited, never the address) |
| `payments` | `payment_accounting_events`; `system_alerts`, only resolved captures |
| `accounts` | `admin_account_events` (migration 0114); `user_invites`: who sent an invitation and for which role, never the address. An application's invitation is under `applications` |
| `operations` | closed tables, through `admin_closed_history()`: refund confirmations, settlement imports, receipts and sync requests, the settlement sync switch (migration 0131), payout rules, creator fee changes, payment recovery, payment security, evidence and Stripe findings, identity match decisions, the auto-activation switch, passkey approvals, withdrawals, recoveries and enforcement |

## Account changes (migration 0114)

- **Recorded:** role, active status and linked creator; email changes; ended sessions; withdrawn invitations; new
  creators; creator ownership; soundboard access; partner keys created and withdrawn; an administrator's Google account
  linked or removed. `from_status` and `to_status` show
  the role and the active status; `creator_link_changed` marks another linked creator. No name and no email address.
- **One transaction:** `app/admin/account_history.py` writes the record together with the change. If it cannot, the
  change fails. A refused or unchanged request writes nothing.
- **Who:** with a passkey grant, the grant's administrator, whatever the API says (`proof` is `passkey`). Without one, the
  caller's live session must belong to an active administrator (`session`); a taken-over API could still name another
  signed-in administrator. Ending sessions and withdrawing invitations or keys need no passkey (owner, Q-75).
- **Google accounts of administrators:** linking happens only through the operator's command (`docs/admin-stepup.md`), so
  it is listed as `operator`; links from before 0114 were copied with their time. Removing one happens only when an
  administrator changes the email address. Never the Google address or id.
- **Append-only:** no runtime role may insert, change or delete a row, and a trigger refuses it to the table's owner too.
  There is no function or route for it. The database owner (the operator) can still disable the trigger.
- **Retention:** no automatic deletion. A shorter time needs an owner decision.
- **Privacy:** ids, codes, times and counts only. After an account is deleted its id stays and names nobody in the live
  database; a backup may hold the name until it expires.

## What it does not show

- **Closed tables:** only the time, what happened and who. Never the amount, the payment, the reason or the decision.
  The settlement sync switch also shows the state it left (`to_status`: `on` or `off`) and `proof`; its reason is not
  shown, only `has_note`.
  `hyperchat_app` still cannot read them. The database enforces it: the function runs as `hyperchat_history`, which may
  SELECT only the times, administrator ids and fixed codes it lists, and write nothing. Nothing logs in as that role, and
  no API role can become it; only the root-only migration login can, through `hyperchat_owner` (owner decision Q-87).
- **Left out on purpose:** the payout steps (batch events, exports, voids, approval rule, clearances), until the owner has
  a sign-in of their own; payment integrity and credit events (provider data, nobody's decision); a creator's own PAN and
  legal acceptances.
- **Who sent an invitation before 0114, if that account was deleted:** the id is lost and the entry says `unknown`.
