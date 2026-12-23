# Who acted on a payout batch: reading the account ids

Owner decision 2026-12-23. The payout page and its API never return another administrator's account id. They say `you`,
`another administrator`, or nothing for an expiry. The ids stay in the database, and only the operator reads them.

## Where they are kept

| Record | Whose id |
|---|---|
| `ledger_payout_batch_events` | who approved, rejected, built the manifest or exported |
| `ledger_payout_manifests` | who built the manifest |
| `ledger_payout_exports` | who made the first export |
| `ledger_payout_export_deliveries` | who fetched each delivery of the file |
| `ledger_payout_approval_policy` | who the recorded approver is, and since when |

- The id comes from the used passkey approval, never from the caller.
- No runtime role may change or delete these rows. A trigger refuses it for the tables' owner too. Someone who controls the
  database owner could switch the trigger off, as for every history table.
- The administrator audit log does not show payout steps (Q-44). Whether the owner alone may see them there is decided
  when the owner has a sign-in of their own.

## Who may read them, and what for

- **Who:** the operator, as `root` on the database server, through the read-only role `hyperchat_readonly`. This is the
  access that already exists. No administrator and no page gets it.
- **What for:** to find out who took a payout step: a question from the owner, an incident, or an audit. Not for routine
  work, and never to tell one administrator who another is without the owner's agreement.
- Reading on DEV or production needs its own approval, like every access to a server.
- Write down the date, the reason, the batch and who asked. The database does not record that these rows were read.

## The query

```sh
psql -X -v ON_ERROR_STOP=1 -v batch=<batch id> -p <port> -d <database> -U hyperchat_readonly
```

```sql
SELECT 'event' AS record, e.event AS step, e.actor_user_id, e.grant_id, e.recorded_at AS at
  FROM public.ledger_payout_batch_events e WHERE e.batch_id = :batch
UNION ALL
SELECT 'manifest', 'manifested', m.actor_user_id, m.grant_id, m.recorded_at
  FROM public.ledger_payout_manifests m WHERE m.batch_id = :batch
UNION ALL
SELECT 'export', 'exported', x.actor_user_id, x.grant_id, x.recorded_at
  FROM public.ledger_payout_exports x WHERE x.batch_id = :batch
UNION ALL
SELECT 'delivery', 'delivery ' || d.delivery_no, d.actor_user_id, d.grant_id, d.delivered_at
  FROM public.ledger_payout_export_deliveries d WHERE d.batch_id = :batch
ORDER BY at, record;
```

An empty `actor_user_id` is an expiry: the payout run recorded it, not a person.

## Limits

- **A deleted account:** its id stays in these records, but may no longer lead to a name or an address. The passkey
  approval row goes with the account; only its id (`grant_id`) stays.
- **Two administrators:** "another administrator" then says who it was. The page does not make anyone anonymous.
- **The approver:** a page that says "you are not the approver" also narrows it down, for the same reason.
- **The server log** names the account at each payout step too. It is not a protected record.
- **Someone who controls the API's database role** can still read the ids of the events and deliveries. This change keeps
  them from the pages, not from that role.
