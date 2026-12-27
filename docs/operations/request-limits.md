# Request limits, session updates and database connections (gate P-12)

The code is `backend/app/security/request_limits.py` (kind of request, limits in memory), `backend/app/db/pool.py`
(pools) and `AuthRepository` (`active_session`, `hit_rate_limit`). Limits per account are **off** until the rollout.
The nginx limits for `location /` are a separate change.

## Settings (per API process)

| Setting | Default | Meaning |
|---|---|---|
| `HYPERCHAT_REQUEST_LIMITS_ENABLED` | `false` | limits per account and for strangers |
| `HYPERCHAT_DB_POOL_GENERAL` | 3 | dashboard, administration, agency, public pages, uploads |
| `HYPERCHAT_DB_POOL_PAYMENTS` | 2 | checkout, status, confirmation, Razorpay and Stripe webhooks; 0: general pool |
| `HYPERCHAT_DB_POOL_OBS` | 2 | `/api/v1/obs` and an overlay's `/api/v1/realtime/pusher/auth`, only with a known token; 0: general pool |
| `HYPERCHAT_DB_POOL_AUTH`, `HYPERCHAT_DB_POOL_AGENCY` | 2, 2 | sign-in and agency sessions, both as `hyperchat_auth` |
| `HYPERCHAT_DB_POOL_MAX` | 4 | the one pool of the worker (alert delivery: 2) |
| `HYPERCHAT_SESSION_TOUCH_SECONDS` | 300 | how often a session's or partner key's last use is written; administrators at most 60; 0: every request |
| `HYPERCHAT_RATE_LIMIT_MEMORY_SECONDS` | 60 | how long a refusal by PostgreSQL is remembered; 0: never |

## Limits per account, when switched on

| Limit | Value | Counts |
|---|---|---|
| Signed-in account | 10/s, burst 100 | creator, administrator or agency account |
| Heavy operations | 20 a minute, burst 10 | the same; the routes in `HEAVY` |
| Stranger | 5/s, burst 100 | address; IPv6 per /64 block |
| All strangers | 50/s, burst 200 | everybody without a session PostgreSQL accepted in the last 10 minutes |

Values are per API process: with 2 processes on one server the real maximum is twice as much. The public, metrics,
webhook, OBS and realtime routes keep only their own limits. Invalid OBS tokens are refused by `app/obs/gate.py`, which is
always on (`docs/obs-audio.md`, "Invalid tokens").

**PostgreSQL decides every request whether a session is valid, in every process.** The memory only picks the limit, so a
sign-out, a deactivation or a revocation counts everywhere with the next request. Because the last use is written at
most every 5 minutes, an idle session can end up to 5 minutes early (administrators: 1 minute), never late.

### OBS links and wrong OBS tokens

`app/obs/gate.py` counts in each API process, always on. The units run 2 processes; a deployment runs the old and the new
ones side by side for a moment (4). What all of them allow **together**:

| Limit | 1 process | 2 processes (normal) | 4 processes (during a deployment) |
|---|---|---|---|
| one usable link, at once | 300 | 600 | 1200 |
| one usable link, a second | 10 | 20 | 40 |
| wrong tokens of one address, at once | 20 | 40 | 80 |
| wrong tokens of one address, a minute | 6 | 12 | 24 |

- **The limits per link in PostgreSQL are shared by all processes and come first for a normal source:** 120 claims, 60
  overlay reads, 30 sessions, 30 channel sign-ins and 30 pictures a minute, 270 at once. The gate's limit only stops a
  link that is used far beyond them.
- Wrong tokens that arrive together and wait for the same query all get their 401, also beyond the 20: at most 1,000 per
  process.
- The list of links is read at most once a second per process, only while unknown tokens come.
- A revoked link is refused by every process at its next request: PostgreSQL checks each one.
- Values approved by the owner on 2026-12-22 (10 a second, 300 at once, per process). A change of the number of processes
  changes the totals: `backend/tests/security/test_obs_gate_limits.py` compares this table with the code and the units.

### Known limit: a creator the process does not know yet

A process counts a real creator as a stranger after its own start, after a new sign-in, and after 10 minutes without a
request from that session, until PostgreSQL has accepted the session once there. About 20 addresses that send invented
session cookies pass nginx's limit for requests carrying a session cookie (it cannot check the cookie, so that is not
authenticated traffic) and can use up the 50/s for all
strangers in both processes (each address gets 5/s in each). **During such a flood those creators may get 429** until a
request of theirs fits or the flood ends. Creators the process already knows are not affected: their requests do not count
as a stranger's. Payments, webhooks, public pages and OBS are not limited here. The sign of it is `request_limited` with
the rule `strangers`; block the addresses in nginx or at Cloudflare, and do not restart the API during the flood.

## Connection budget

Per PostgreSQL server. `backend/tests/security/test_request_limits.py` computes it from the defaults, the units and
`deploy/postgres/roles.sql` and fails when the old and the new processes of a deployment no longer fit together.

| Role | Normal maximum | Old and new at once | Limit |
|---|---|---|---|
| `hyperchat_app`: API 2 × (3 + 2 + 2), worker 4, cleanup 1 | 19 | 37 | 40 |
| `hyperchat_auth`: API 2 × (2 + 2) | 8 | 16 | 16 |
| `hyperchat_lifecycle`: API 2 × 1, worker 2 | 4 | 8 | 8 |
| step-up verifier (its own deployment: the old one stops first, 4 + 4 would not fit) | 4 | 5 | 5 |
| alert delivery, payment monitors, rates, invoice scan | 2 each | 2 each | 2 each |
| ledger poster, settlement sync, payment recovery | 1 each | 1 each | 1 each |
| `hyperchat_readonly` (operators) | 5 | 5 | 5 |
| `hyperchat_worker` (no unit uses it) | 0 | 0 | 2 |
| **All limits together** | | | **87** |
| migrations, backup, restore check, owner's sessions (no limit of their own) | | | 10 reserved |

Since migration 0118 the first owner, the owner transfer and the application invitation use the sign-in pool, one
connection each: the numbers above do not change, but one of them can wait behind two running sign-ins. The legacy
password import and its report use one `hyperchat_auth` connection of their own: never run them during a deployment,
when the old and the new processes may need all 16.

PostgreSQL's default of 100 connections keeps 3 for the superuser: 87 + 10 = 97. Before the window, check that the
server really has at least that:

```sql
SHOW max_connections;
SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname LIKE 'hyperchat%' ORDER BY 1;
SELECT usename, count(*) FROM pg_stat_activity GROUP BY 1 ORDER BY 2 DESC;
```

A second API server needs a budget of its own first: it adds 14 `hyperchat_app`, 8 `hyperchat_auth` and 2
`hyperchat_lifecycle` connections, twice that during a deployment.

## Order and rollback

1. The frontend change first (it understands the new 429).
2. `deploy/postgres/roles.sql`: the new connection limits count at once, nothing restarts.
3. The API release, with `HYPERCHAT_REQUEST_LIMITS_ENABLED` unset. Watch the pools in `/health` on the server's socket.
4. Switch the limits on, restart the API. Only when they are on and verified may the nginx limit for requests carrying a
   session cookie be raised (`deploy/README.md`).

Back: unset the switch; `HYPERCHAT_DB_POOL_GENERAL=4` with payments and OBS at 0 gives one pool as before;
`HYPERCHAT_SESSION_TOUCH_SECONDS=0` and `HYPERCHAT_RATE_LIMIT_MEMORY_SECONDS=0` write on every request as before. Put
the connection limits back only after the old release runs.

## What to watch

`/health` on the server's socket shows per pool (`database.pools`, of the process that answers): size, free, waiting
now, and since the start how many requests waited, for how long in total, and how many gave up. Payments or OBS waiting is the alarm: their
pools should almost never be full. Refusals are the security event `request_limited` with the rule (`account`, `heavy`,
`address`, `strangers`), limited as in `app/security/refusals.py`.
