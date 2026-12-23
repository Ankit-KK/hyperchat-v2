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
- **`accounts_since`:** from when the `accounts` area is complete. Earlier account changes are only in the server log,
  except invitations and Google links.
- **`proof`:** how the named account was established. `passkey`: this administrator's passkey approved exactly this
  change. `session`: the API said so; that is no proof of who it was. Since migrations 0135 and 0137 (below) it is an
  administrator who was signed in at that moment; a record from before may name one who was not. Empty: not
  an account, not recorded, or from before migration 0135 with a passkey whose purpose is not certain. It comes from
  `stepup_actor_records` through `admin_record_proof()` (migration 0136, `9026` until its turn), which the API may only
  ask about one record at a time. The admin site shows it beside the account.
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
| `operations` | closed tables, through `admin_closed_history()`: refund confirmations, settlement imports, receipts and sync requests, payout rules, creator fee changes, payment recovery, payment security, evidence and Stripe findings, identity match decisions, the auto-activation switch, passkey approvals, withdrawals, recoveries and enforcement |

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

## Which records can be trusted (migration 0135; `9025` until its turn)

**The API's own login roles (`hyperchat_app`, `hyperchat_auth`) can only add a true event.**

| Record | What the database checks |
|---|---|
| `application_events` | The same transaction made exactly this change to this application, now, and names the same administrator. One event per change. The API cannot set the id or the time, and cannot change or delete a row |
| `streamer_name_changes` | The same transaction gave the creator this name. The named person is the creator's owner, or an administrator who is signed in. From 0136 on, the old name is the one it had, and every change of a name has its record |
| `user_signups` (who reviewed, when) | Written only together with the decision, dated now, and never changed afterwards |
| `creator_status_events` | No runtime role writes it. Two trusted functions do |
| A rejection and its reason (0136) | Only with a passkey for exactly this application and reason. The reason never changes afterwards, and no application is created already rejected |
| `kyc_restrict_creator`, `kyc_revoke_grace` | The name is an administrator who is signed in |

**The administrator stays signed in until the write is finished.** Every check above goes through
`admin_session_hold`, which no runtime role may run.

- It locks the administrator's account and one session until the transaction ends. Ending the session, switching the
  account off or removing the role waits for the write, or came first and the write is refused.
- **With a passkey** it is the passkey's own session. **Without one** nothing names a session, so it is some live session
  of that administrator, not necessarily the one of the request: if that one is ended while another is live, the write
  passes.
- Expiry is compared with the real clock. An expiry after the check and before the commit does not stop the write.
- Only READ COMMITTED is accepted. **Before a deployment:** `SHOW default_transaction_isolation` must answer
  `read committed` for each runtime role, or every such write is refused.

**Passkeys and sessions are not the same proof.**

- **With a passkey:** the transaction can name only the administrator who gave it, whether the record or the passkey comes
  first. Two administrators' passkeys never go into one transaction.
- **`stepup_actor_records.grant_id`** is set only on a row that this passkey's own action writes about its own target.
  Anything else done in the same transaction is recorded without it. Before this migration, every such row was marked.
- **Without a passkey** (a note, a manual invitation, a suspension, a KYC restriction; before 0136 also a rejection and an
  administrator's rename) the name must be an
  administrator who is signed in at that moment. It is not proof: a taken-over API could make a real change under the
  name of another signed-in administrator. `grant_id` is empty there, and nothing calls it proven.

**Trusted functions.** They run as the schema owner, with a fixed search path, so the checks above do not look inside
them. `backend/tests/stepup/test_audit_record_rights_db.py` fails when one is added, or when who may run one changes.
The first three and the last are the ones the test finds. All: owner `hyperchat_owner`, `SECURITY DEFINER`, no execute right for `PUBLIC`, `pg_temp` last in the search path.

| Function | Who may run it | Inputs | Why it is needed, and what it checks |
|---|---|---|---|
| `kyc_change_creator_status` | `hyperchat_lifecycle` | creator, change, expected status, administrator, reason, expected payment account | Changes a creator's status, which no API role may do. The name is an administrator who is signed in; activating and reactivating need the passkey once enforcement is active |
| `onboarding_auto_activate` | `hyperchat_lifecycle` | creator, expected payment account | The automatic activation. It takes no name and records nobody |
| `onboarding_issue_invite` | `hyperchat_lifecycle` | application, hash of the link, days valid, administrator, automatic or not | An approved application's invitation without a passkey (migration 0038). The name is an administrator who is signed in, or nobody when automatic |
| `agency_application_reject`, `agency_application_approve` | `hyperchat_app` | application, administrator (and the reason) | The only writers of an agency application's decision. Both need the administrator's passkey, a rejection in draft too (0136). Since 0137 the name is an administrator who is signed in |
| `agency_affiliation_refused_rejects_application` | nobody (a trigger) | none: the refused partnership's row | Rejects the application of an existing creator who used an agency invitation. It records nobody |

0136 adds three functions with the same owner and search path. Two are triggers nobody may run:
`stepup_guard_application_reject` and `streamer_rename_recorded`. `admin_record_proof` (table, record id) may be run by
`hyperchat_app`; it only reads, and answers `passkey`, `session` or nothing.

No runtime role owns a table, may become another role, or may switch a trigger off. The API's Linux account may log in as
`hyperchat_app`, `hyperchat_worker`, `hyperchat_lifecycle` and `hyperchat_auth` (`deploy/postgres/pg_ident*.conf`), so a
taken-over API has all four and can also call the functions above with the name of any administrator who is signed in,
also one who did not ask. It cannot log in as the owner, for migrations or as `hyperchat_stepup`, which makes
the passkey grants.

**This does not fully prevent impersonation.** Two gaps stay open in the defect tracker:

- **`ADM-IMPERSONATE-RESIDUAL`:** the database gets a name, not the session of the person asking. Being signed in is not
  proof that this administrator asked. Only a passkey ties an action to a person.
- **`ADM-SESSION-FORGE`:** `hyperchat_auth` signs people in, so it can also create a session for any active
  administrator. A taken-over API can therefore first create the session that these checks ask for.

## Only an administrator who is signed in (migration 0137; `9027` until its turn)

**Until the write is finished:** each of 0137's functions that writes also calls `admin_session_hold` (above), after its
own locks and before its first write. The two reads only check, through `admin_session_present` (0122), so a statement or
cursor that began before the session ended is refused too. A session that ends after the check does not stop the read. All
of them refuse REPEATABLE READ and SERIALIZABLE.

**The rule:** 28 functions that take an administrator's name refuse one who has no live session. Before, an active
account was enough, signed in or not. 0137 changes 25 of them (agencies, creator fees and rates, exchange-rate page,
creator classification, KYC). 0122 changes the ledger's entry list, its summary and the settlement preview.

**Invitations (0137):** an invitation that the API writes itself names such an administrator too, never nobody. An
automatic invitation still names nobody; it is written by `onboarding_issue_invite` only.

- **Refused:** never signed in; session expired (idle or absolute) or ended, also ended in the same transaction; account
  switched off; no administrator any more; unknown id; no name.
- **The answer** is `not_authorized` (for `agency_owner_invite_withdraw`: `false`). Nothing is written.
- **Passkeys are unchanged.** Every action that needed one still does. A session never replaces it.
- **Automatic work is unchanged.** Didit's signed webhook names nobody and needs no session.
- **Not covered:** `payment_refund_confirm` gets the same check in migration 0134.
- **Rights are unchanged:** `hyperchat_app` alone may run the 28. The invitation's trigger function may be run by nobody.

Being signed in is not proof that this person asked: both gaps above stay open.

**A former or deleted administrator.**

- **Switch administrators off, never delete them.** Their name then stays readable in the user list.
- After a deletion every history keeps the id, also who reviewed an application, who created an agency and who decided a
  partnership. The audit log shows "account" and the id, without a name. An application's page keeps the id too.
- An id is never given to another account: the API's roles cannot choose or change one.
- A name that an earlier deletion had already emptied stays empty.

## What it does not show

- **Closed tables:** only the time, what happened and who. Never the amount, the payment, the reason or the decision.
  `hyperchat_app` still cannot read them. The database enforces it: the function runs as `hyperchat_history`, which may
  SELECT only the times, administrator ids and fixed codes it lists, and write nothing. Nothing logs in as that role, and
  no API role can become it; only the root-only migration login can, through `hyperchat_owner` (owner decision Q-87).
- **Left out on purpose:** the payout steps (batch events, exports, voids, approval rule, clearances), until the owner has
  a sign-in of their own; payment integrity and credit events (provider data, nobody's decision); a creator's own PAN and
  legal acceptances.
- **Who sent an invitation before 0114, if that account was deleted:** the id is lost and the entry says `unknown`.
