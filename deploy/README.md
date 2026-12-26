# Deployment (VPS)

One Ubuntu VPS runs Nginx, the FastAPI API (systemd, Uvicorn on the Unix socket /run/hyperchat-api.sock), PostgreSQL and,
later, the background worker. The frontend is deployed separately (Vercel).

| Environment | API host | Database | Status |
|---|---|---|---|
| v2 development | `api.quicktestspace.site` | `hyperchat_dev` on cluster `17/hyperchat_dev` (port 5433), on DEV's own host since 2026-12-07 (see "DEV on its own host") | running; the only environment for development and testing |
| production | `api.hyperchat.space` | `hyperchat` on cluster `17/hyperchat` (port 5432) | reserved: deployed and idle until the final cutover phase |

The development API trusts only development frontend origins (`HYPERCHAT_FRONTEND_URL=https://app.quicktestspace.site`,
`HYPERCHAT_ALLOWED_ORIGINS=http://localhost:5173`); it never trusts the production site.

`hyperchat_restore_test` (on the stopped, retained `15/restoretest` cluster on the production VPS) is the read-only restore of the legacy
production dump. It is a migration source only and never an application database.

### DEV on its own host (PostgreSQL 17)
**Done 2026-12-07:** DEV runs on a host of its own with PostgreSQL 17; the VPS serves production only, and its DEV
cluster `15/restoretest` is stopped and kept. PostgreSQL 17 is the only target version. The tooling still defaults to the
old placement, so on DEV's host every command passes the 17 setting below; every other value is refused:

| | Shared VPS (until 2026-12-07; still the tools' default) | DEV's own host (current) |
|---|---|---|
| Cluster | `15/restoretest` :5433 | `17/hyperchat_dev` :5433 (`setup_cluster.sh 17 hyperchat_dev 5433 hyperchat_dev`: UTF8, C.UTF-8, DEV ident map) |
| Backup unit drop-in | `hyperchat-dev-pgbackup.service.d/cluster-15-restoretest.conf` | `.../cluster-17-hyperchat_dev.conf` (sets `HYPERCHAT_BACKUP_CLUSTER`) |
| Isolation audit | `bash deploy/check_isolation.sh dev` | `HYPERCHAT_DEV_CLUSTER=17/hyperchat_dev bash deploy/check_isolation.sh dev` |
| Port, socket, database, env files | 5433, `/var/run/postgresql`, `hyperchat_dev`, unchanged | the same |

DEV's own host is a VM on Oracle Cloud (aarch64). It was earlier used for PAY-15 database testing; those two old
clusters (`15/pay15test`, `17/pay15test`) stay on it, stopped (start mode manual) and never written by DEV. Its setup
as planned before the move (installed 2026-12-07): Ubuntu 24.04 LTS as installed (no OS upgrade); `python3.14` and
`python3.14-venv` from the deadsnakes PPA, the only packages that PPA may supply (apt preferences pin, signing key
checked against Launchpad's recorded fingerprint; community-maintained, so its security updates are watched and
applied by hand), with a hash-pinned standalone CPython build as the fallback; Ubuntu's nginx 1.24 (the DEV vhost uses
`listen 443 ssl http2;`, which 1.24 and 1.25+ both accept; CI checks the DEV files on 1.24); PostgreSQL 17 from PGDG
(the application's only version; the PostgreSQL 15 binaries are installed beside it only to restore retained historical sets); only the DEV units, vhost (`api.quicktestspace.site.conf`), catch-all and the four DEV snippets are installed there, never a
`hyperchat-prod-*` unit or `api.hyperchat.space*` file; the PostgreSQL 15 binaries stay installed while any DEV set
taken on `15/restoretest` is in retention (docs/backup-recovery.md); `nginx_fingerprints.txt` records the VPS, so the new
host gets its own install record.

Two host facts the repository does not show:
- `setup_cluster.sh` grants CONNECT on the new database to every application role, including `hyperchat_invoice_scan`.
  On DEV that grant is deliberately revoked until the invoice scanner is approved; activating the scanner grants it again.
- The DEV backup monitor (S0-6) is installed on DEV's host but is not in this repository.

The PAY-15 6b gate kit (`deploy/pay15-6b/`) is bound to the VPS's DEV cluster and is
not used on the new host.

## DEV website on Oracle

**Status: files only.** Nothing here is installed, deployed or switched on; no DNS record points to it. Every install
and DNS step below needs its own approval. The design and its review are kept with the
coordination records.

The complete DEV website (marketing pages, creator pages, sign-in, creator dashboard, admin, partner portal, OBS
overlays) runs on DEV's own host beside the API. The marketing website stays its own repository and is served from
its pinned build, unchanged.

### Hosts

| Host | Served by | DEV password |
|---|---|---|
| `quicktestspace.site` | web app (`hyperchat-web`, 127.0.0.1:3000), zone public; marketing paths forwarded to the marketing build | yes |
| `www.quicktestspace.site` | nginx: 308 to the apex | no (redirect only) |
| `auth.quicktestspace.site` | web app, zone auth | yes |
| `dashboard.quicktestspace.site` | web app, zone dashboard | yes |
| `overlay.quicktestspace.site` | web app, zone overlay (OBS browser sources) | **no** |
| `admin.quicktestspace.site` | admin app (`hyperchat-admin`, 127.0.0.1:3001) | yes |
| `partners.quicktestspace.site` | agency app (`hyperchat-agency`, 127.0.0.1:3003; PR 321) | yes |
| `api.quicktestspace.site` | FastAPI, unchanged (`api.quicktestspace.site.conf`) | **no** |

`app.quicktestspace.site` is in the web app's built-in host map but has no DNS record and no vhost; it is removed from
the API's settings at activation. The marketing build is served by `hyperchat-site-internal.conf` on 127.0.0.1:8081
(clean URLs, its 404 page, its four permanent redirects, immutable `/assets/`), and the web app forwards its fixed
allow-list there (`MARKETING_ORIGIN=http://127.0.0.1:8081`, `apps/web/lib/marketing.ts`). Creator slugs never clash
with those paths: every forwarded name is in the backend's `RESERVED_SLUGS`.

### Files

| File | What |
|---|---|
| `systemd/hyperchat-frontend.slice` | one budget for all three apps: MemoryHigh 1280M, MemoryMax 1536M, MemorySwapMax 256M, CPUQuota 100% (one of two CPUs), CPUWeight 20, TasksMax 512 |
| `systemd/hyperchat-{web,admin,agency}.service` | Next.js standalone `server.js` on IPv4 loopback (`HOSTNAME=localhost` with `--dns-result-order=ipv4first`), own user, the API unit's hardening (not MemoryDenyWriteExecute), OOMScoreAdjust 500, per-app MemoryMax, start limit 5 in 300 s, every backend path in InaccessiblePaths |
| `{web,admin,agency}.env.example` | runtime names only; no database setting or backend secret (tested) |
| `nginx/quicktestspace.site.conf`, `admin.…`, `partners.…` | the vhosts: one certificate `quicktestspace.site` for the seven names |
| `nginx/hyperchat-site-internal.conf` | the marketing build on 127.0.0.1:8081 |
| `nginx/conf.d/hyperchat-frontend.conf` | http-context page limit and no-query log format; goes to `/etc/nginx/conf.d/`, which loads before every site |
| `nginx/snippets/hyperchat-frontend-*.conf` | shared TLS, headers, password, logs, limits and proxy settings |
| `nginx/snippets/hyperchat-public-limit-zone.conf` | the API's public zone no longer counts the real local peer 127.0.0.1 |
| `.github/workflows/dev-website-build.yml` | manual arm64 build of the artifacts |

### Sessions, cookies, origins and CSRF

- **The session cookie belongs to the API host only.** It is `__Host-hc_session` (no `Domain`, `Secure`, `HttpOnly`,
  `Path=/`) on `api.quicktestspace.site`; no frontend host ever holds or reads it. Every authenticated call is a
  browser request to the API with `credentials: "include"` and the `x-csrf-token` header. The agency portal has its
  own cookie and CSRF token (PR 321).
- **SameSite:** every frontend host and the API share the registrable domain `quicktestspace.site`, so they are
  same-site and `HYPERCHAT_SESSION_COOKIE_SAMESITE=lax` works, as in production. DEV is `none` today, for frontends on
  `localhost`; `lax` ends that (owner decision at activation).
- **Origins per surface** (`docs/admin-auth-boundary.md`, "Origin tiers"); the CSRF Origin check uses the same lists:

| API setting | Origins | Checked for |
|---|---|---|
| `HYPERCHAT_SESSION_ORIGINS` | `https://auth.quicktestspace.site`, `https://dashboard.quicktestspace.site` | credentialed CORS and the CSRF Origin check of every non-admin session request, login, invite acceptance |
| `HYPERCHAT_DONOR_ORIGINS` | `https://quicktestspace.site`, `https://auth.quicktestspace.site` | Origin check of checkout, attempts, confirm, upload grants, signups (`/confirm-application` is on the auth host); CORS without credentials |
| `HYPERCHAT_OVERLAY_ORIGINS` | `https://overlay.quicktestspace.site` | the OBS-token Origin gate; CORS without credentials |
| `HYPERCHAT_ADMIN_ORIGINS` | `https://admin.quicktestspace.site` | the only credentialed origin on admin and MFA routes; admin sessions answer only there |
| `HYPERCHAT_AGENCY_ORIGINS` | `https://partners.quicktestspace.site` | the partner portal's session and CSRF Origin check |
| `HYPERCHAT_FRONTEND_URL`, `HYPERCHAT_PUBLIC_URL` | `https://quicktestspace.site` | links the API builds (Stripe returns, creator pages) |
| `HYPERCHAT_AUTH_URL`, `HYPERCHAT_DASHBOARD_URL` | `https://auth.quicktestspace.site`, `https://dashboard.quicktestspace.site` | email links, the Didit return page |
| `HYPERCHAT_ALLOWED_ORIGINS` | drop `https://app.quicktestspace.site` | the flat list, now covered by the tiers |

  Also at activation: `HYPERCHAT_GOOGLE_REDIRECT_ORIGINS` (the auth host); the worker's
  `HYPERCHAT_FRONTEND_REVALIDATE_URL=http://localhost:3000/api/revalidate` and `HYPERCHAT_FRONTEND_REVALIDATE_SECRET`
  once the refresh route is deployed (`localhost`, not `127.0.0.1`: the route answers only on hosts the web app maps
  as public); the step-up verifier's `HYPERCHAT_WEBAUTHN_ORIGINS=https://admin.quicktestspace.site` (RP id unchanged,
  `quicktestspace.site`, so passkeys stay valid). R2 CORS (owner, Cloudflare): media `PUT` from the apex and the
  dashboard host; invoices from the partner host.

### What keeps working behind the DEV password

The password (HTTP basic auth, one file typed by the owner) covers every frontend host except `overlay.` and `www.`
(a redirect). nginx clears the `Authorization` header before proxying, so the password never reaches an app.
- **Provider webhooks** (Razorpay, Stripe, Didit, Telegram, Discord) go to `api.`, which has no password.
- **Google sign-in:** the callback is on `api.` (`HYPERCHAT_GOOGLE_REDIRECT_URI` unchanged), then the browser is sent
  to the auth host, where it already holds the password.
- **Razorpay and Stripe Checkout** run in the tester's browser; Stripe's return to `/{slug}` and Razorpay's in-page
  result come back to the same browser.
- **Didit's return page** (`dashboard./kyc/return`) opens in the same browser.
- **Email links** (auth host): the tester's browser asks once. A mail scanner gets 401; tokens are redeemed only by a
  click, never on page load, so nothing is used up.
- **OBS browser sources** cannot send a password, so `overlay.` has none; every overlay page needs a valid OBS token
  and the host is noindex.
- **Let's Encrypt:** port 80 serves `/.well-known/acme-challenge/` with no password.
- **Server-side rendering** reaches the API through local nginx (an `/etc/hosts` line maps `api.quicktestspace.site`
  to `127.0.0.1`); the API's public limit does not count that real peer, and a header can never claim it
  (`tests/e2e/nginx_ratelimit_check.sh`).

### Headers and logs

| Header | Set by |
|---|---|
| `Strict-Transport-Security`, `X-Content-Type-Options`, `X-Robots-Tag: noindex, nofollow` | nginx only (`hyperchat-frontend-server.conf`); the apps' copies are hidden |
| `Content-Security-Policy` (per-request nonce), `X-Frame-Options`, `Referrer-Policy`, `Cache-Control` | the apps only |
| `Cache-Control` on the marketing `/assets/` | the internal marketing server only |

`robots.txt` answers `Disallow: /` on every frontend host. Access logs never carry a query string or referrer (email
tokens, order ids); error logs only at `crit`. `/api/revalidate` answers 404 from outside.

### Resources

| | Measured (DEV host, read-only, 2026-12-08 22:42Z) | Estimate (not measured) |
|---|---|---|
| CPU | 2 cores, aarch64, load about 0.1 | the apps mostly idle; short rendering bursts, capped at one core |
| Memory | 11.9 GB, 10.9 GB available; swap 4 GB unused | web 150-350 MB, admin and agency 100-200 MB each; hard cap 1.5 GB for all three |
| Backend memory peaks | API 296 MiB (cap 1 GiB), worker 111 MiB, alert delivery 66 MiB, nginx 9 MiB, PostgreSQL 36 MiB (`shared_buffers` 128 MB) | unchanged by the website |
| Disk | 96 GB, 87 GB free; `/opt` 1.5 GB | about 50-150 MB per release, three kept per app: under 1 GB |
| Release size | admin standalone 23 MB, static 0.9 MB (local x86-64 build, 2026-12-09) | arm64 similar, to be read from the first workflow run |

PostgreSQL keeps `OOMScoreAdjust=-900` and the backend 0; the apps run at +500, so the kernel ends one of them first.
The slice caps them at one CPU and 1.5 GB together; no backend unit has a CPUWeight, so the slice's 20 yields to all
of them. The host's disk scheduler is `none`, so `IOWeight` may have no effect and is not relied on. Releases are
rebuildable and not backed up; the apps write only their `/var/cache/hyperchat-*` directory.

### Build (no server involved)

`.github/workflows/dev-website-build.yml`, started by hand with two full commit SHAs (this repository, the marketing
website). It runs on `ubuntu-24.04-arm` because the standalone output carries native packages for the build machine
(`sharp` is traced, checked on a local build), with Node from `frontend/.nvmrc`, the frozen lockfile, the DEV API
built in, `MARKETING_ORIGIN=http://127.0.0.1:8081`, and the marketing site built with its own `npm ci` and
`npm run build` (`VITE_SITE_URL=https://quicktestspace.site`, never indexable). It starts every app, checks a page per
zone, and uploads one tarball per app plus `SHA256SUMS` and `MANIFEST.txt`. It has `contents: read` only and no
secrets. The agency app is built once `apps/agency` is on main.

### Install (server, each step approved; nothing below has been run)

1. Node: the official `node-v<.nvmrc>-linux-arm64.tar.xz`, checked against the release's signed `SHASUMS256.txt`,
   unpacked root-owned to `/opt/hyperchat-node/<version>`; `/opt/hyperchat-node/current` points at it.
2. Users `hyperchat-web`, `hyperchat-admin`, `hyperchat-agency`: system users, no shell, own group only, not in
   `www-data`, no `pg_ident` line.
3. Copy the workflow's artifact to the host, check `sha256sum -c SHA256SUMS`, unpack each app to
   `/opt/hyperchat-<app>/releases/<commit12>` (`root:hyperchat-<app>`, directories 0750, files 0640, no access for
   other). The marketing build goes to `/opt/hyperchat-site/releases/<commit12>`, which only nginx reads:
   `root:www-data` throughout, directories 0750, files 0640 (`/opt/hyperchat-site` itself included; the website apps
   cannot see it, `InaccessiblePaths`). Point each `current` at its new release.
4. Env files from the examples: `/etc/hyperchat-<app>/<app>.env`, `root:hyperchat-<app>` 0640.
5. Units and the slice into `/etc/systemd/system`; `systemctl daemon-reload`; start each app (not yet enabled) and
   check it on its loopback port with a `Host:` header per zone. **Hard stop:** run `ss -ltn` now; each app must be
   listening on exactly `127.0.0.1:3000`, `127.0.0.1:3001`, `127.0.0.1:3003` and on no other address (not `::1`, not
   `*`). Anything else: stop the apps and do not continue to the nginx, DNS or enable steps until it is fixed.
6. `/etc/hosts`: `127.0.0.1 api.quicktestspace.site`.
7. The owner types the DEV password into `/etc/nginx/hyperchat-dev.htpasswd` (`root:www-data` 0640).
8. DNS (owner) for the seven names; then one certificate with certbot's webroot (`/var/www/acme`), cert name
   `quicktestspace.site`; renewal dry run.
9. The site files into `sites-available` and `sites-enabled`, the snippets into `snippets/`, the http-context file
   into `conf.d/`; `nginx -t`; reload. Run `bash deploy/check_isolation.sh dev`.
10. The API settings above, in one approved window, after a backup of each env file; restart the API and worker.
11. `systemctl enable` the three apps.

### Switch and rollback

- **New release:** unpack to a new `releases/<commit12>` (checked), point `current` at it, restart the app, verify.
  Keep the last three releases.
- **Rollback of a release:** point `current` at the previous release and restart (seconds).
- **Rollback of the whole website:** disable and stop the three apps, remove the three vhosts and reload nginx, put
  the backed-up API env files back and restart the API and worker. The API, PostgreSQL, the backups and the API vhost
  are untouched by every step. The API's local exemption may stay (it only stops counting 127.0.0.1).

### Verify

- Each host answers as its zone; `www.` 308 to the apex; `robots.txt` disallows everywhere.
- **Hard stop, as in install step 5:** `ss -ltn` shows the apps on `127.0.0.1:3000`, `:3001`, `:3003` and the
  marketing server on `127.0.0.1:8081`, nothing on another address (any other result fails the install; roll back).
- Without the password: 401 on every host but `overlay.` and `api.`; ACME on port 80 served.
- One copy each of HSTS, `X-Content-Type-Options` and `X-Robots-Tag` per response; one CSP from the app.
- An unsigned webhook still gets the API's own refusal, not nginx's 401.
- The API sees server-side reads from 127.0.0.1 and does not rate-limit them.
- No `token=` or `order_id=` in `/var/log/nginx/access.log`.
- `systemctl show hyperchat-frontend.slice -p MemoryCurrent -p CPUUsageNSec` within the caps. Next.js renames its
  process to `next-server`, so find a service's process with `systemctl show -p MainPID --value hyperchat-<app>`
  (never by `server.js`), then read `VmRSS` in `/proc/<pid>/status`.
- `bash deploy/check_isolation.sh dev` passes, including the website section.
- The marketing build: `find /opt/hyperchat-site \( ! -user root -o ! -group www-data -o \( ! -type l -perm /0027 \) \) -print` prints
  nothing, and `runuser -u www-data -- test -r /opt/hyperchat-site/current/dist/index.html` succeeds (nginx can read
  it, nobody else).
- The next scheduled backup, off-site copy and monitor run still pass; the backend smoke suites still pass.

### Open points

- **ARM64 is not verified** until the workflow has run once; the local checks ran on Windows x86-64.
- The apps bind `HOSTNAME=localhost` with `NODE_OPTIONS=--dns-result-order=ipv4first`, not the literal `127.0.0.1`:
  bound to `127.0.0.1`, the web app's proxy rewrites to a host name its map does not know and the auth, dashboard and
  overlay zones answer 404 (checked locally 2026-12-09, also under plain `next start`). With `localhost` all three
  answer 200, and `ipv4first` prefers `127.0.0.1` when `localhost` has both addresses. If `localhost` mapped to `::1`
  alone, Node would still bind `::1`: the install's `ss -ltn` check (a hard stop, step 5 and Verify) catches that and
  any other case. A test refuses any other bind setting.
- The apex and `www` of `quicktestspace.site` point to another server today; the owner confirms what is there before
  any DNS change.
- The public IP is ephemeral: if it is ever lost, every A record must change and certificate renewal fails meanwhile.
- `BindPaths` over the release's `.next/cache` under `ProtectSystem=strict`, and the cache write path itself, are
  checked on the first install.

## Contents
```
systemd/hyperchat-api.service   API unit (runs as user hyperchat, hardened, never root)
systemd/hyperchat-{web,admin,agency}.service, hyperchat-frontend.slice  DEV website apps and their
                                shared budget ("DEV website on Oracle"; not installed)
systemd/hyperchat[-prod]-api.socket  the API's only listener: /run/hyperchat[-prod]-api.sock, root:www-data 0660
                                (security audit run-5, NV5-2: only nginx and root can connect; no TCP port)
systemd/hyperchat-cleanup.{service,timer}  daily cleanup of expired auth/security rows (03:15 UTC)
systemd/hyperchat-worker.service  DEV background worker (Phase 8: donation audio, voice transcription)
systemd/hyperchat-prod-api.service, hyperchat-prod-cleanup.{service,timer}  PRODUCTION API + cleanup (03:45 UTC)
systemd/hyperchat-prod-worker.service  PRODUCTION background worker (jobs, realtime outbox, notifications; not installed yet)
systemd/hyperchat[-prod]-alert-delivery.service  operator alerts -> Discord as hyperchat_alertdelivery (migration 0054;
                                its own OS user and env file, deploy/alert-delivery.env.example; not installed yet)
systemd/hyperchat-alert-delivery.service.d/payment-alert-bot.conf  DEV: the alert bot's token as a systemd credential
                                ("Alert bot token as a systemd credential (DEV)")
systemd/hyperchat[-prod]-paymonitor.{service,timer}  SEC-06 payment monitor every 5 min as hyperchat_paymonitor
                                (migration 0054; deploy/paymonitor.env.example; not installed yet)
                                Install steps and the roles.sql prerequisite: docs/operations/launch-gate-0054.md
systemd/hyperchat[-prod]-rates.{service,timer}  exchange-rate writer, an hourly pass (records once a day) as
                                hyperchat_rates (migration 0065, F-1; deploy/rates.env.example; not installed yet).
                                roles.sql and the pg_ident line go first: 0065 stops while the role is missing.
                                The unit ships in the same package as 0065 (from 0065 the worker cannot record
                                rates), and the worker's api.env drops HYPERCHAT_EXCHANGE_RATES_ENABLED. On an
                                empty exchange_rates table (production's first deploy) the first version is an
                                audited owner override (docs/payments-api.md, "Exchange rates"); nothing records
                                before it.
systemd/hyperchat[-prod]-invscan.{service,timer}  agency invoice PDF scanner as hyperchat_invoice_scan (migration
                                0077 (D2); deploy/invscan.env.example, deploy/invoice-scan/; not installed yet).
systemd/hyperchat[-prod]-ledger-poster.{service,timer}  ledger poster (shadow), a bounded pass every 15 min as
                                hyperchat_ledger_poster, no network (deploy/ledger-poster.env.example; off by default; not
                                installed yet). Create its user and /opt tree before the next release-trees switch:
                                docs/operations/ledger-poster.md
                                Both run from their own release tree, never the API's ("Process release trees")
nginx/00-catchall.conf          drops unknown hostnames / bare-IP requests
nginx/api.quicktestspace.site.conf   v2 development API vhost (TLS via Let's Encrypt)
nginx/api.hyperchat.space.acme.conf  PRODUCTION vhost, bootstrap phase (port 80 only, for the first certificate)
nginx/api.hyperchat.space.conf  PRODUCTION API vhost (port 80 + 443 -> unix:/run/hyperchat-prod-api.sock)
nginx/snippets/                 per-IP rate limits (install to /etc/nginx/snippets/): public read API
                                hyperchat-public-limit*.conf (DEV zone), hyperchat-prod-public-limit*.conf (production zone);
                                provider webhooks (T22) hyperchat-webhook-limit*.conf, hyperchat-prod-webhook-limit*.conf;
                                every other path (P-12) hyperchat-app-limit*.conf, hyperchat-prod-app-limit*.conf
postgres/setup_cluster.sh       create/check a cluster, roles and peer-auth mapping (idempotent)
postgres/roles.sql              hyperchat_owner / migrator / app / worker / readonly / lifecycle (KYC PR4:
                                creator status transitions only; re-run roles.sql and the pg_ident map before
                                migration 0023)
                                / auth (migration 0024: authentication flows; the only role that writes admin
                                credentials or sessions; HYPERCHAT_DB_AUTH_USER; docs/admin-auth-boundary.md)
                                / history (migration 0114, NOLOGIN: the reader of the administrators' history; its
                                steps and their order: "Administrators' history reader")
postgres/pg_hba.conf, pg_ident.conf  Unix-socket peer auth only; PostgreSQL is never exposed. pg_hba.conf lists
                                EVERY login role (a missing one falls through to the generic peer rule and
                                cannot connect); sync_pg_hba.sh places the HyperChat rule above every local
                                rule that could match its roles (PostgreSQL uses the first match), or fails closed;
                                pg_hba.conf also holds the terminal reject rules, which sync_pg_hba.sh keeps last
postgres/sync_pg_ident.sh       makes the cluster's "hyperchat" ident map exactly its template (missing lines added,
                                stale ones removed, never duplicated); setup_cluster.sh picks the template per cluster
postgres/roles_audit.sh         role drift audit (SQL for psql): what roles.sql would change, plus any password;
                                check_isolation.sh runs it on the live cluster
check_isolation.sh              read-only server audit of one environment (dev|prod): file ownership, every
                                symlink hop and ancestor directory of the code, mount points, units, service
                                account, pg_hba coverage, rule order and terminal rejects, pg_ident, role drift;
                                needs namei (util-linux)
postgres/pg_ident.production.conf    ident map of the PRODUCTION cluster only (hyperchat-prod; no DEV user)
tools/readonly_lint.py          local lint for scripts meant to be read-only (OPS-2 S3; "Running commands against a server")
tools/nginx_drift_check.sh, nginx_fingerprints.txt  local nginx drift check vs recorded deployed hashes (OPS-2 S4)
tools/legacy_asset_inventory.py  read-only inventory of creator logo / background URLs (D-M2b, CRE-8): CSV + summary,
                                no URL is fetched; the copy plan is docs/operations/legacy-asset-migration-plan.md
backup/                         nightly verified backup sets: production (02:30 UTC) and DEV (02:00 UTC), 14-day
                                retention keeping the newest 3; optional encrypted off-site copies (disabled);
                                restore verification and recovery runbooks: docs/backup-recovery.md
systemd/hyperchat[-prod]-stepup.{socket,service}  step-up (passkey) verifier, S1: its own OS user, no network,
                                a socket only the API user reaches (docs/admin-stepup.md; not installed yet)
stepup.env[.production].example template for /etc/hyperchat[-prod]-stepup/stepup.env (verifier settings only, no secrets)
api.env.example                 template for /etc/hyperchat/api.env (DEV; no secrets)
api.env.production.example      template for /etc/hyperchat-prod/api.env (PRODUCTION; no secrets)
```

## API sockets (security audit run-5, NV5-2)
Each API listens only on a Unix socket that systemd owns: `hyperchat-api.socket` (`/run/hyperchat-api.sock`, DEV) and
`hyperchat-prod-api.socket` (`/run/hyperchat-prod-api.sock`), both `root:www-data 0660`, handed to uvicorn as fd 3.
DEV and production shared one VPS until 2026-12-07, and 127.0.0.1 is shared by every OS user on a host, so a loopback TCP port let the DEV
user (or anything running as it) connect to production and forge `X-Forwarded-For`. Now only nginx (group www-data)
and root can connect; `app.core.proxy` takes the right-most `X-Forwarded-For` hop from a socket peer, and a socket peer
without the header is a local deploy check. No OS user but nginx may be in group www-data (`check_isolation.sh`).

- **Stopping the API:** `systemctl stop` of the service alone does not keep it down: the socket still listens and the next
  request starts it again. Stop both: `systemctl stop hyperchat-api.socket hyperchat-api.service` (production:
  `hyperchat-prod-api.*`). For a database restore follow `docs/backup-recovery.md`, which also disables and locks them.
- **Local health check (root):** `curl -fsS --unix-socket /run/hyperchat-api.sock http://localhost/health`
  (production: `/run/hyperchat-prod-api.sock`). There is no `127.0.0.1:8000` / `:8001` any more.
- **Switching a host:** `deploy/tools/api-socket-install.sh <dev|prod>` (owner-run, with its own approval; DEV first)
  and `deploy/tools/api-socket-rollback.sh <dev|prod>`. The install refuses a release without `app/core/proxy.py`:
  an older release behind the socket would see every client as unknown (one shared rate-limit bucket).

## Release layout
```
/opt/hyperchat/releases/<commit>/{backend/, database/, venv/, backend/RELEASE}
/opt/hyperchat/current -> releases/<commit>
/opt/hyperchat-alerts/{releases/<commit>/{backend/,venv/}, current}      root:hyperchat-alerts 0750 (RG-1)
/opt/hyperchat-paymonitor/{releases/<commit>/{backend/,venv/}, current}  root:hyperchat-paymonitor 0750 (RG-1)
/opt/hyperchat-rates/{releases/<commit>/{backend/,venv/}, current}       root:hyperchat-rates 0750 (RG-1)
/opt/hyperchat-invscan/{releases/<commit>/{backend/,venv/}, current}     root:hyperchat-invscan 0750 (RG-1)
/opt/hyperchat-ledger/{releases/<commit>/{backend/,venv/}, current}      root:hyperchat-ledger 0750 (RG-1)
/etc/hyperchat/api.env                      (root:hyperchat 0640, never in Git)
/etc/systemd/system/hyperchat-api.{socket,service}   (from deploy/systemd)
/etc/nginx/sites-available/api.quicktestspace.site   (from deploy/nginx)
/etc/nginx/snippets/hyperchat-public-limit{,-zone}.conf   (from deploy/nginx/snippets)
/etc/nginx/snippets/hyperchat-webhook-limit{,-zone}.conf  (from deploy/nginx/snippets, T22)
/etc/nginx/snippets/hyperchat-app-limit{,-zone}.conf      (from deploy/nginx/snippets, P-12)
```

## Deploy a commit
1. `git archive <commit> backend database | ssh root@VPS "[ -d /opt/hyperchat/releases ] && mkdir /opt/hyperchat/releases/<commit> && tar -x -C /opt/hyperchat/releases/<commit>"`
   - **The application directories already exist,** as `root:hyperchat 0750`. On a fresh server, create them once: `install -d -o root -g hyperchat -m 750 /opt/hyperchat /opt/hyperchat/releases` (production: step 2 of its section).
   - **Never `mkdir -p` them:** that creates `root:root 0755` parents, so the service user would reach its code only through "other" access, which `check_isolation.sh` refuses.
2. `python3.14 -m venv .../venv && .../venv/bin/pip install --isolated --require-hashes --no-deps --only-binary :all: -r .../backend/requirements.lock`
   - **The hash lock** (`backend/requirements.lock`) pins every distribution of `requirements.txt` with its SHA-256 hashes. Its header holds the `uv pip compile` command that regenerates it after `requirements.txt` changes, and CI fails while the two differ.
   - **Wheels only, no build:** `--only-binary :all:` means no sdist is ever built as root, so no build backend is fetched unhashed. `--isolated` ignores pip configuration and `PIP_*` variables. A missing wheel is a failed install, never a build.
3. `echo <commit> > .../backend/RELEASE`; `chown -R root:hyperchat .../<commit>`; `chmod -R g+rX,g-w,o-rwx .../<commit>`
   - **Process trees (RG-1), once alert delivery or the payment monitor is installed:**
     `bash deploy/tools/release-trees.sh copy <dev|prod> <commit>` copies `backend/` and `venv/` of this release into
     `/opt/hyperchat[-prod]-alerts` and `/opt/hyperchat[-prod]-paymonitor` (see "Process release trees").
4. **Hard rule from migration 0054 on (coordinator 2026-11-30):** the worker no longer sends operator alerts, only
   `hyperchat[-prod]-alert-delivery` does. A release that migrates to 0054 or later therefore installs and starts that
   unit **in the same window**, or the release stops:
   - before migrating: `roles.sql` has run on the cluster (0054's grants name its two roles), and
     `bash deploy/tools/check-alert-delivery.sh pre <dev|prod> <commit>` passes (the unit and its env file are
     installed, and step 3 copied `<commit>` intact into both process trees);
   - after migrating and switching the release: `systemctl enable --now hyperchat[-prod]-alert-delivery`, then
     `bash deploy/tools/check-alert-delivery.sh post <dev|prod>` must pass (it also refuses unless the API, alert
     delivery and the payment monitor run the same, intact release, and unless the running process has passed its
     start check). A FAIL means it is not shown that alerts reach anyone: fix
     it, or roll back both the release and the migration (`alembic downgrade 0053`), before the window closes.
   Details and the payment monitor: `docs/operations/launch-gate-0054.md`.

   **Required step for a release with the platform-fee route (gate P-3):** it needs migration 0102's protections in the
   database (a passkey grant and the 366-day limit, checked by the database itself). Both must pass, or the release stops:
   - before migrating: `bash deploy/tools/check-fee-protections.sh pre <dev|prod> <commit>` (the release carries 0102
     with both rules);
   - after migrating: `bash deploy/tools/check-fee-protections.sh post <dev|prod> <commit>` (the database is at 0102 or
     later **and** really has the protections; the version alone is never enough). Run it again after a restore or a
     downgrade.
   The check changes nothing, and whatever it cannot check is a FAIL. It helps only when the release steps call it: the
   real barrier is the route, which asks the database the same question before every change and refuses (503,
   `fee_protections_unverified`) without a clear yes.
   **Required for a release that crosses migration 0118, in either direction:** code and migration are one release, with
   the services stopped and disabled. Follow `docs/operations/sign-in-release-0118/README.md`. Before anything starts,
   `bash deploy/tools/check-release-head.sh <dev|prod> <commit>` must pass: no release refuses the wrong side of 0118 by
   itself.
   Migrations (as root, peer-mapped to hyperchat_migrator):
   `cd .../database && PYTHONDONTWRITEBYTECODE=1 HYPERCHAT_MIGRATION_DSN="postgresql+psycopg://hyperchat_migrator@/<db>?host=/var/run/postgresql&port=<port>" ../venv/bin/alembic upgrade head`
   (no bytecode from root: see "Rules")
   (Phase 5 brings `0009`: one nullable column, `moderation_actions.actor_user_id`; no table rewrite,
   its foreign key briefly locks `users` against writes (bounded by `lock_timeout` = 10 s).
   Apply it before step 5: the Phase 5 code writes the column, the previous release ignores it, so a
   code rollback needs no schema downgrade.)
5. `ln -sfn /opt/hyperchat/releases/<commit> /opt/hyperchat/current && systemctl restart hyperchat-api`
   Once the process trees exist (RG-1), switch with `bash deploy/tools/release-trees.sh switch dev <commit>` instead
   of `ln -sfn`: it moves the API's, alert delivery's and the monitor's `current` together, and refuses, changing
   nothing, unless both trees hold an intact copy. Then also `systemctl restart hyperchat-alert-delivery` when it is
   enabled (the monitor is a oneshot: its next run uses the new release).
   From Phase 8 on, also the worker (same release, environment file and user):
   first time `install -o root -g root -m 644 deploy/systemd/hyperchat-worker.service /etc/systemd/system/`,
   `systemctl daemon-reload && systemctl enable --now hyperchat-worker`; afterwards
   `systemctl restart hyperchat-worker` with every release switch. (Phase 8 brings `0011`: two new tables,
   `jobs` and `donation_transcripts`, no change to existing ones; the previous release ignores them.
   Phase 9 brings `0012`: one new table, `realtime_outbox`; the previous release ignores it. Realtime stays
   off until `HYPERCHAT_REALTIME_ENABLED=true` and a Pusher app is configured, see `docs/realtime.md`.
   Phase 10 brings `0013`: two widened CHECK constraints on `realtime_outbox`; the previous release ignores the
   new values. The DEV nginx site changed (query-free logging of `/api/v1/obs/` and `/api/v1/realtime/`): repeat step 6.
   Phase 11 brings `0014`: a widened `jobs.kind` and `moderation_actions.action_source`, the new
   `moderator_notifications` table and two columns on each callback table; the previous release ignores them.
   Bots stay off until `HYPERCHAT_BOTS_ENABLED=true` with dedicated test bots, see `docs/bots.md`.
   `0015` drops one UNIQUE index on `moderation_actions` (no row changes); the previous release works without it,
   and its downgrade deliberately does not rebuild it.
   `0016` adds three nullable columns to `banned_donors` (no table rewrite; its foreign key briefly locks `users`
   against writes, bounded by `lock_timeout`); the previous release ignores them.
   `0018` (D6) moves `secondary` creators to `primary` and narrows the two Razorpay account CHECK constraints; it
   stops without changes if any donation was created on `secondary`. The previous release keeps working (it only
   ever writes `primary`). From this release on, production refuses to start with `rzp_test_` Razorpay keys and
   DEV with `rzp_live_` keys.)
6. Nginx (required from Phase 4 on: the public read API's per-IP rate limit; repeat whenever
   `deploy/nginx/` changed). As root, with the files of the same `<commit>`:
   - back up what is installed: `/etc/nginx/sites-available/api.quicktestspace.site` and any existing
     `/etc/nginx/snippets/hyperchat-public-limit*.conf`, `hyperchat-webhook-limit*.conf` and `hyperchat-app-limit*.conf` (e.g. to `/root/...bak-<commit>`);
   - install the snippets and the site file, owned by root, mode 0644:
     `install -o root -g root -m 644 deploy/nginx/snippets/hyperchat-public-limit-zone.conf deploy/nginx/snippets/hyperchat-public-limit.conf deploy/nginx/snippets/hyperchat-webhook-limit-zone.conf deploy/nginx/snippets/hyperchat-webhook-limit.conf deploy/nginx/snippets/hyperchat-app-limit-zone.conf deploy/nginx/snippets/hyperchat-app-limit.conf /etc/nginx/snippets/`
     `install -o root -g root -m 644 deploy/nginx/api.quicktestspace.site.conf /etc/nginx/sites-available/api.quicktestspace.site`;
   - `nginx -t` must pass **before** anything is reloaded; then `systemctl reload nginx`
     (a reload, not a restart: no dropped connections);
   - **once, for P-12:** the public, webhook and website limits now count an IPv6 client by its /64 block. nginx answers a
     reload after such a key change with success and **keeps the old configuration**, so this one installation needs
     `systemctl restart nginx`. Before it, compare the origins in `hyperchat-app-limit-zone.conf` with the
     `HYPERCHAT_*_ORIGINS` lines of `/etc/hyperchat/api.env` (both lists must be equal). After it, `nginx -T` must show
     `zone=hyperchat_app_address`, and 130 quick requests to `/api/v1/auth/session` must end in 429 with `Retry-After: 1`.
     Order: website, API, then nginx. Back: the saved files, `nginx -t`, again a **restart**;
   - **The limit for session cookies (`rate=600r/s` in `hyperchat-app-limit-zone.conf` and `hyperchat-prod-app-limit-zone.conf`) is temporary and configurable, not
     an approved production capacity.** It counts every request carrying a session cookie. nginx cannot check the cookie,
     so this is not authenticated traffic. Do not raise it before all of these are done, in this order:
     1. the API's limits are on (`HYPERCHAT_REQUEST_LIMITS_ENABLED=true`) and the API is restarted;
     2. they are verified on that server, past nginx, as root (production: `hyperchat-prod-api.sock`):
        `curl -s --unix-socket /run/hyperchat-api.sock -D - -o /dev/null -H 'Cookie: __Host-hc_session=invented' 'http://localhost/api/v1/auth/session?n=[1-300]' | grep -iE '^(HTTP|retry-after|cache-control)' | sort | uniq -c`
        must show 429 answers with `Retry-After` and only `no-store`, and the API's log must show the security event
        `request_limited`: that event is the proof, since another limit could also answer 429;
     3. a controlled measurement on the intended production infrastructure gives the value, with headroom;
     4. the owner approves that value. The limits per address, per IPv6 /64 block and per account in the API stay as they are;
   - if `nginx -t` fails: restore the backups (remove snippets that did not exist before), confirm
     with `nginx -t` that the previous configuration is back, and do **not** reload.
7. `curl -fsS --unix-socket /run/hyperchat-api.sock http://localhost/health` (as root), then the end-to-end checks in `tests/e2e/`
   (on the dev API: `HYPERCHAT_SMOKE_SAMESITE=none`, matching its cross-site cookie setting;
   `nginx_ratelimit_check.sh` verifies the rate-limit snippets).

First admin on a fresh environment (prompts for the password on the server, refuses once an admin
can sign in): `cd .../current/backend && PYTHONDONTWRITEBYTECODE=1 ../venv/bin/python -m app.cli --env-file /etc/hyperchat/api.env
bootstrap-admin --email <admin email>`.

Cleanup timer: `install -m 644 deploy/systemd/hyperchat-cleanup.{service,timer} /etc/systemd/system/`,
`systemctl daemon-reload && systemctl enable --now hyperchat-cleanup.timer`.

### Media cleanup deployment gates
The daily cleanup can delete media (donor uploads, soundboard objects, creator images), which is not backed up. It
deploys **held**: keep `HYPERCHAT_MEDIA_CLEANUP_HOLD=true` in `api.env`. Each gate is per environment (DEV first) and
each release step needs the owner's approval.

1. **Donor address check.** The daily upload limit is per client address. After the deploy, request one upload grant
   from a known outside connection, then read (as `hyperchat_readonly`)
   `SELECT ip_address, endpoint, request_count FROM public.rate_limits WHERE endpoint LIKE 'upload:%:day'`.
   The address must be that connection's public address, not a proxy, loopback or one shared value.
2. **Bucket isolation.** The environment has its own bucket; its R2 tokens are scoped to that bucket only and cannot
   list or delete in another environment's bucket; no other environment's database stores this bucket's base.
3. **Dry run.** `python -m app.cli cleanup --dry-run` (as the cleanup unit runs it). Review the three media lines;
   for soundboard objects check `eligible`, `eligible_bytes`, `referenced_missing` and `blocked`.
4. **No recovery.** Copy what must be recoverable, or accept that a wrong delete is permanent.
5. **Release.** `HYPERCHAT_MEDIA_CLEANUP_HOLD=false`; for soundboard objects also
   `HYPERCHAT_SOUNDBOARD_CLEANUP_DELETE_BUCKET=<this bucket>`. Check the next run's lines.

Set the hold again before any migration, restore or media preload.

Rollback (across migration 0118 only as in `docs/operations/sign-in-release-0118/README.md`): point `current` back to the previous release (and restore the previous
`/etc/hyperchat/api.env` backup if it changed), then restart `hyperchat-api` (and, from Phase 8 on,
`hyperchat-worker`; a release before Phase 8 has no `app.worker`: `systemctl stop hyperchat-worker` instead).
Once the process trees exist, all three roll back together: `release-trees.sh copy dev <previous>` (needed only when
the trees never held `<previous>`, e.g. a release from before RG-1), then `release-trees.sh switch dev <previous>`,
then restart the API, the worker and alert delivery. Below 0054 alert delivery is not needed: stop it instead.

## Process release trees (RG-1: alert delivery and the payment monitor)
The 0054 processes run as their own OS users (`hyperchat[-prod]-alerts`, `hyperchat[-prod]-paymonitor`), which are
in no group but their own. The API's tree (`/opt/hyperchat[-prod]`, `root:<API user> 0750`) is closed to them, and
the API's group would also open `api.env` and the step-up socket to them, so, as the step-up verifier does, each runs
a root-owned copy of the same release from its own tree:

| | DEV | PRODUCTION |
|---|---|---|
| Alert delivery | `/opt/hyperchat-alerts`, `root:hyperchat-alerts 0750` | `/opt/hyperchat-prod-alerts`, `root:hyperchat-prod-alerts 0750` |
| Payment monitor | `/opt/hyperchat-paymonitor`, `root:hyperchat-paymonitor 0750` | `/opt/hyperchat-prod-paymonitor`, `root:hyperchat-prod-paymonitor 0750` |
| Exchange-rate writer (0065) | `/opt/hyperchat-rates`, `root:hyperchat-rates 0750` | `/opt/hyperchat-prod-rates`, `root:hyperchat-prod-rates 0750` |
| Invoice PDF scanner (0077, D2) | `/opt/hyperchat-invscan`, `root:hyperchat-invscan 0750` | `/opt/hyperchat-prod-invscan`, `root:hyperchat-prod-invscan 0750` |
| Ledger poster (shadow) | `/opt/hyperchat-ledger`, `root:hyperchat-ledger 0750` | `/opt/hyperchat-prod-ledger`, `root:hyperchat-prod-ledger 0750` |

- **Layout:** `releases/<commit>/{backend/,venv/}` (no `database/`: migrations run from the API's tree only) and
  `current -> releases/<commit>`. Everything is root-owned, group read-only, nothing for "other"; the process user can
  write nothing in it. The units run `current/venv/bin/python -m app.<module>`, never a venv console script (a copied
  script's shebang still names the API's tree).
- **Create once (with the OS user, before the first copy):** `install -d -o root -g hyperchat-alerts -m 750
  /opt/hyperchat-alerts /opt/hyperchat-alerts/releases`, and the same for `hyperchat-paymonitor` (production: the
  `-prod-` names). Never `mkdir -p`.
- **Every release:** `deploy/tools/release-trees.sh copy <env> <commit>` after the API's release is built (step 3),
  `check-alert-delivery.sh pre <env> <commit>` before migrating, `release-trees.sh switch <env> <commit>` in place of
  `ln -sfn` (step 5). `release-trees.sh verify <env> [<commit>]` is the read-only check (also run by
  `check-alert-delivery.sh` and covered by `check_isolation.sh`).
- **Import probe as each user:** `cd /opt/hyperchat-alerts/current/backend && sudo -u hyperchat-alerts ../venv/bin/python -B -c
  "import app.alert_delivery"` (and `hyperchat-paymonitor` with `app.paymonitor`) must exit 0.
- **Rollback:** `copy` the previous release if the trees never held it, then `switch` to it: the three `current`
  links always move together.

### Alert bot token as a systemd credential (DEV)
DEV alert delivery posts as its own payment-alert bot, never the API's bot. Its token is not in an env file.
- **Files:** the raw one-line token file `/etc/hyperchat-alerts/payment-alert-bot.token`, `root:root 0600`, which
  `hyperchat-alerts` cannot read. The drop-in `systemd/hyperchat-alert-delivery.service.d/payment-alert-bot.conf` goes
  to `/etc/systemd/system/hyperchat-alert-delivery.service.d/`, `root:root 0644`. Its `LoadCredential=` hands the
  process a private copy (`$CREDENTIALS_DIRECTORY/discord-bot-token`).
- **The env file** `alert-delivery.env` must then have **no** `HYPERCHAT_DISCORD_BOT_TOKEN` line. It sets
  `HYPERCHAT_ALERT_DISCORD_BOT_ID` (the payment-alert bot's id), the channel and its allow-list entry.
- **The process refuses to start (exit 2, a reason code in the journal, never the value) when:**
  - the credential is missing, not a regular file, empty, more than one line or not token-shaped;
  - an environment token is set beside it (`credential_and_env_token`);
  - Discord says the token belongs to another bot (`wrong_bot`) or refuses it (`bot_check_rejected`).

  While Discord cannot be reached, the process stays up, sends nothing and asks again (`docs/alerting.md`).
- **Checks:** `check-alert-delivery.sh pre dev <commit>` requires the file to be `root:root 0600` and no environment
  token once the drop-in is installed. `check_isolation.sh dev` audits the file's owner and mode and the path to it,
  and that `hyperchat-alerts` cannot read it.
- **Install** (its own owner go; needs a release containing this code): back up and edit `alert-delivery.env`, install
  the drop-in, `systemctl daemon-reload`, `systemd-analyze verify hyperchat-alert-delivery.service`, run
  `check-alert-delivery.sh pre`, then restart only `hyperchat-alert-delivery`.
- **Production** has no drop-in yet and keeps the environment token until its own switch.

### Stripe monitor (W8, migration 0088): not installed, a separate owner go
`systemd/hyperchat[-prod]-paymonitor-stripe.{service,timer}` run `python -m app.paymonitor --provider stripe` every 5
minutes: the Stripe capture monitor and the refund / dispute reconciler (OD-9 (b)). They are in the repository only:
**not installed and not enabled; installing them, and typing the key, is a separate owner go.**
- **User, tree, role:** its own OS user `hyperchat[-prod]-stripemon`, release tree `/opt/hyperchat[-prod]-stripemon`
  and environment file `/etc/hyperchat[-prod]-stripemon/stripemon.env` (`stripemon.env.example`: no Razorpay value),
  so it cannot read the Razorpay monitor's keys. The database role stays `hyperchat_paymonitor` (OD-S08-1): one
  `pg_ident` line per environment maps the new user to it (`sync_pg_ident.sh`, then reload PostgreSQL).
  `release-trees.sh` copies, switches and verifies the tree with the others once `/opt/<tree>` exists, and ignores it
  until then; `check_isolation.sh` skips it until its unit or tree is installed. Install steps (documentation only,
  each part of the owner go): `useradd --system --no-create-home --shell /usr/sbin/nologin hyperchat[-prod]-stripemon`;
  `install -d -o root -g hyperchat[-prod]-stripemon -m 750 /opt/hyperchat[-prod]-stripemon
  /opt/hyperchat[-prod]-stripemon/releases /etc/hyperchat[-prod]-stripemon`; the env file root:<user> 0640;
  `release-trees.sh copy` then `switch` of the running release.
- **Key:** its own read-only restricted Stripe key (`rk_...`, OD-S2), typed by the owner into
  `/etc/hyperchat[-prod]-stripemon/stripe-monitor.key` (root:root 0600) and handed to the process only as the
  systemd credential `stripe-monitor-key` (`LoadCredential`). Never in an environment file, argv or a log. Refused at
  start, before any request or heartbeat: a full `sk_` key, and a key of the wrong mode (`HYPERCHAT_APP_ENV=production`
  needs `rk_live_`, every other environment `rk_test_`; a test key in production would list an empty account and open
  the gate). The production env file must therefore say `HYPERCHAT_APP_ENV=production`. The recovery's `--key-file`
  follows the same rule.
- **Connections:** `hyperchat_paymonitor` has `CONNECTION LIMIT 2` (`deploy/postgres/roles.sql`); each monitor holds
  one connection at a time, so the two timers fit, with nothing to spare. A refused connection is a failed run, and a
  failed Stripe run closes the Stripe payout gate and Stripe checkout readiness until a later run succeeds.
- **Before enabling: the right account.** The mode check cannot tell two Stripe accounts apart. Before the timer is
  enabled, have the installed key retrieve one known Checkout Session of ours (a `cs_` id from `donations` of that
  environment, or one the owner created in that account) with `GET /v1/checkout/sessions/<id>`; a `resource_missing`
  answer means the key belongs to another
  account: do not enable.
- **Before enabling (gate S-8):** confirm in the sandbox that `GET /v1/checkout/sessions`, `/v1/refunds` and
  `/v1/disputes` accept `created[gte]` / `created[lte]` with `has_more` / `starting_after` paging. The contiguous
  reconciler coverage relies on the created filter being exact (the order of a page does not matter).
- **Deploy together:** migration 0088 replaces the monitor definers' signatures. The Razorpay monitor code of this
  release calls the new ones, so the code and the migration go out together (the DEV timer is off).
- **Recovery:** `python -B -m app.payments.recover --provider stripe --key-file <root-only file with the recovery's own
  rk_ key> --env-file ... --order ... --operator ... --reason ...` (root, as the Razorpay recovery).

## Production API (`api.hyperchat.space`)
Reserved for the final cutover phase: V2 is developed and tested against DEV only. Production runs
on its own VPS; until 2026-12-07 DEV ran next to it there, fully separated as below:

| | DEV | PRODUCTION |
|---|---|---|
| Host name | `api.quicktestspace.site` | `api.hyperchat.space` |
| FastAPI listener (NV5-2) | `/run/hyperchat-api.sock` (root:www-data 0660) | `/run/hyperchat-prod-api.sock` (root:www-data 0660) |
| OS user | `hyperchat` | `hyperchat-prod` |
| Releases / current | `/opt/hyperchat/releases/<commit>`, `/opt/hyperchat/current` | `/opt/hyperchat-prod/releases/<commit>`, `/opt/hyperchat-prod/current` |
| Environment file | `/etc/hyperchat/api.env` | `/etc/hyperchat-prod/api.env` (root:hyperchat-prod 0640) |
| systemd | `hyperchat-api`, `hyperchat-worker` (Phase 8), `hyperchat-cleanup.timer` | `hyperchat-prod-api`, `hyperchat-prod-worker` (not installed yet, below), `hyperchat-prod-cleanup.timer` |
| Database | `hyperchat_dev`, cluster `17/hyperchat_dev` :5433 on DEV's own host (`15/restoretest` on the VPS until 2026-12-07) | `hyperchat`, cluster `17/hyperchat` :5432 |
| Ident map | `pg_ident.conf` | `pg_ident.production.conf` (the DEV user has no mapping) |
| Rate-limit zone | `hyperchat_public` | `hyperchat_public_prod` |

Steps marked **[YOU]** are your action; **[APPROVAL]** need explicit approval before they run. Every
step runs as root with the files of the same reviewed `<commit>`; stop on the first failure. DEV files
are never edited: record their fingerprints first (`sha256sum /etc/hyperchat/api.env
/etc/nginx/sites-available/api.quicktestspace.site /etc/nginx/snippets/hyperchat-public-limit*.conf
/etc/systemd/system/hyperchat-*.service /etc/postgresql/15/restoretest/*.conf`) and compare at the end.

1. **DNS [YOU]** — `api.hyperchat.space A <server IPv4>` (DNS only, no proxy; no AAAA: the VPS has
   no global IPv6). Check: `getent hosts api.hyperchat.space`.
2. **User and directories [APPROVAL]** —
   `useradd --system --home-dir /opt/hyperchat-prod --no-create-home --shell /usr/sbin/nologin hyperchat-prod`;
   `install -d -o root -g hyperchat-prod -m 750 /opt/hyperchat-prod /opt/hyperchat-prod/releases`.
3. **Nginx, port 80 only [APPROVAL]** —
   `install -o root -g root -m 644 deploy/nginx/api.hyperchat.space.acme.conf /etc/nginx/sites-available/api.hyperchat.space`;
   `ln -s /etc/nginx/sites-available/api.hyperchat.space /etc/nginx/sites-enabled/api.hyperchat.space`;
   `nginx -t` must pass, then `systemctl reload nginx`. Check:
   `curl -sI http://api.hyperchat.space/` → 301 to https.
4. **TLS [APPROVAL]** — `certbot certonly --webroot -w /var/www/acme -d api.hyperchat.space`
   (one certificate, this single name; renewed by `certbot.timer`). Check that
   `/etc/letsencrypt/live/api.hyperchat.space/{fullchain,privkey}.pem` exist and that the renewal
   reloads nginx (e.g. a `deploy-hook = systemctl reload nginx` in
   `/etc/letsencrypt/renewal/api.hyperchat.space.conf`).
5. **Production environment [APPROVAL]** —
   `install -d -o root -g hyperchat-prod -m 750 /etc/hyperchat-prod`;
   `install -o root -g hyperchat-prod -m 640 deploy/api.env.production.example /etc/hyperchat-prod/api.env`;
   generate the auth secret on the server without printing it:
   `printf 'HYPERCHAT_AUTH_SECRET=%s\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" >> /etc/hyperchat-prod/api.env`.
   Check: it differs from DEV
   (`[ "$(grep -h ^HYPERCHAT_AUTH_SECRET= /etc/hyperchat/api.env)" != "$(grep -h ^HYPERCHAT_AUTH_SECRET= /etc/hyperchat-prod/api.env)" ]`),
   no `localhost` origin, `SAMESITE=lax`, `APP_ENV=production`, `DB_NAME=hyperchat`, `DB_PORT=5432`.
6. **PostgreSQL isolation, production cluster only [APPROVAL]** — `bash deploy/postgres/setup_cluster.sh 17 hyperchat 5432`
   (from a root-only checkout). For `17/hyperchat` it makes the `hyperchat` map of the cluster's `pg_ident.conf`
   exactly `pg_ident.production.conf` (`sync_pg_ident.sh`: missing lines added, the DEV user's lines removed,
   nothing duplicated); for the DEV clusters `15/restoretest` and `17/hyperchat_dev` exactly `pg_ident.conf`; any other cluster is refused. Preview the
   change read-only first:
   `bash deploy/postgres/sync_pg_ident.sh deploy/postgres/pg_ident.production.conf /etc/postgresql/17/hyperchat/pg_ident.conf | diff /etc/postgresql/17/hyperchat/pg_ident.conf -`.
   Each changed file is backed up to `<file>.bak-<timestamp>` and its diff printed; the server must report no
   error in the new files (`pg_hba_file_rules`, `pg_ident_file_mappings`) before the reload, and postgres must
   connect after it, or the backups are put back and the script stops. Re-running it changes nothing.
   Verify: `bash deploy/check_isolation.sh prod` (pg_ident lines OK); `sudo -u hyperchat psql -h /var/run/postgresql -p 5432 -U hyperchat_app -d hyperchat -c 'select 1'`
   **fails** (DEV user denied); the same as `hyperchat-prod` succeeds; the DEV API still works
   (`curl -fsS --unix-socket /run/hyperchat-api.sock http://localhost/health` → database ok); `/etc/postgresql/15/restoretest/pg_ident.conf`
   is unchanged.
7. **Backup** — `systemctl start hyperchat-pgbackup.service`; record the new
   `/var/backups/hyperchat/hyperchat_<UTC>.dump`, `sha256sum -c` its `.sha256`, and `pg_restore -l` it. With the
   current script the set also has a `.manifest.json` (written last); verify it by restoring it into a scratch cluster:
   `PYTHONDONTWRITEBYTECODE=1 python -m app.backup.restore_check --env prod ... --scratch --scratch-user postgres --roles-sql /root/hyperchat-roles-<commit>/roles.sql`.
   The release has no `deploy/`, so `--roles-sql` names a root-only copy of this commit's `deploy/postgres/roles.sql`,
   staged and hash-checked as in docs/backup-recovery.md "Verifying a set".
8. **Release build** — as in "Deploy a commit" steps 1–3, under `/opt/hyperchat-prod/releases/<commit>`,
   owned `root:hyperchat-prod`; import check as `hyperchat-prod`
   (`sudo -u hyperchat-prod .../venv/bin/python -c "import app.main"`).
9. **Migration [APPROVAL]** — `alembic current` must be `0008`, then
   `cd /opt/hyperchat-prod/releases/<commit>/database && PYTHONDONTWRITEBYTECODE=1 HYPERCHAT_MIGRATION_DSN="postgresql+psycopg://hyperchat_migrator@/hyperchat?host=/var/run/postgresql&port=5432" ../venv/bin/alembic upgrade head`
   → `0009`. Verify `moderation_actions.actor_user_id` (uuid, nullable, no default, FK `users` ON DELETE
   SET NULL, validated) and that every table count is unchanged.
10. **systemd** — `install -o root -g root -m 644 deploy/systemd/hyperchat-prod-*.{service,socket,timer} /etc/systemd/system/`
    (the glob covers the API service and its socket, the cleanup service and its timer, and also copies the worker
    and verifier unit files, which this step does not enable: they have their own approved steps);
    `ln -sfn /opt/hyperchat-prod/releases/<commit> /opt/hyperchat-prod/current` (once the 0054 processes are installed:
    `release-trees.sh copy prod <commit>` after step 8 and `release-trees.sh switch prod <commit>` here instead,
    "Process release trees");
    `systemctl daemon-reload && systemctl enable --now hyperchat-prod-api.socket hyperchat-prod-api hyperchat-prod-cleanup.timer`.
    Check: `curl -fsS --unix-socket /run/hyperchat-prod-api.sock http://localhost/health` → `"environment":"production"`, the PROD label,
    release `<commit>`, database ok; `NRestarts` 0.
11. **Nginx, HTTPS [APPROVAL]** —
    `install -o root -g root -m 644 deploy/nginx/snippets/hyperchat-prod-public-limit-zone.conf deploy/nginx/snippets/hyperchat-prod-public-limit.conf deploy/nginx/snippets/hyperchat-prod-webhook-limit-zone.conf deploy/nginx/snippets/hyperchat-prod-webhook-limit.conf deploy/nginx/snippets/hyperchat-prod-app-limit-zone.conf deploy/nginx/snippets/hyperchat-prod-app-limit.conf /etc/nginx/snippets/`;
    `install -o root -g root -m 644 deploy/nginx/api.hyperchat.space.conf /etc/nginx/sites-available/api.hyperchat.space`;
    `nginx -t`, then `systemctl reload nginx` (if it fails: restore the port-80 file, remove the six
    production snippets, `nginx -t`, no reload).
12. **Health** — `curl -fsS https://api.hyperchat.space/health` → only `{"status":"ok","database":{"status":"ok"}}` (release,
    environment and label are shown to 127.0.0.1 callers only, security audit F5); `curl -sI http://api.hyperchat.space/` → 301;
    bare IP still 444 / handshake rejected; listeners: only 22/80/443 public, 5432/5433/8000/8001 on
    127.0.0.1; DEV fingerprints unchanged; journals and nginx error log clean.
13. **Smoke tests** — read-only first (Phase 4 public endpoints, unauthenticated 401/403/CSRF/CORS
    checks). The first admin is created by you **[YOU]**:
    `cd /opt/hyperchat-prod/current/backend && PYTHONDONTWRITEBYTECODE=1 ../venv/bin/python -m app.cli --env-file /etc/hyperchat-prod/api.env bootstrap-admin --email <admin email>`.
    Authenticated checks against production need an account you choose **[APPROVAL]**.
    Payments (after the live Razorpay keys are set **[APPROVAL]**): `cd /opt/hyperchat-prod/current/backend &&
    PYTHONDONTWRITEBYTECODE=1 ../venv/bin/python -m app.cli --env-file /etc/hyperchat-prod/api.env payment-health` must print `mode=live
    status=ok` and exit 0 before any donor checkout (D7: one read-only probe, no order). On DEV the same command
    must print `mode=test`.

Production rollback (no step is automatic):
- application: `ln -sfn /opt/hyperchat-prod/releases/<previous> /opt/hyperchat-prod/current && systemctl restart hyperchat-prod-api`
  (once the 0054 processes are installed: `release-trees.sh copy prod <previous>` if needed, then
  `release-trees.sh switch prod <previous>`, which moves all three `current` links together);
  first run the PAY-15 L4 check from the current release, `HYPERCHAT_READONLY_DSN=… ../venv/bin/python -m
  app.payments.operator deploy-check --target-release <previous> --releases-root /opt/hyperchat-prod/releases`
  (`<previous>` = the release id, the directory name under `releases/`, e.g. `0963113493c7`),
  and roll back only on exit 0 (exit 2: revert the applied reversals first, docs/payments-api.md);
  first release: `systemctl disable --now hyperchat-prod-api hyperchat-prod-cleanup.timer`;
- Nginx: `rm /etc/nginx/sites-enabled/api.hyperchat.space` (and the two production snippets), `nginx -t`, reload;
- migration: 0009 stays (the previous release ignores the column); `alembic downgrade 0008` only by
  explicit decision; restoring the backup over production only with explicit approval;
- PostgreSQL map: copy back the `pg_ident.conf.bak-<timestamp>` that step 6 printed, `pg_ctlcluster 17 hyperchat reload`;
- environment: remove the production units, `/etc/hyperchat-prod`, `/opt/hyperchat-prod` and the user.

## Production worker (`hyperchat-prod-worker`, not installed; every step needs approval)
`deploy/systemd/hyperchat-prod-worker.service` runs `python -m app.worker` for production: the job queue (donation
audio / TTS, voice transcription, moderator notifications) and the realtime outbox publisher (Pusher). It is the DEV
worker unit with only the user, paths and environment file changed (a test keeps the two identical otherwise).

| | |
|---|---|
| OS user / group | `hyperchat-prod` (the production API's user; never root, never `hyperchat`) |
| Release | `/opt/hyperchat-prod/current`: the **same** release as `hyperchat-prod-api`, switched together |
| Environment | `/etc/hyperchat-prod/api.env` (root:hyperchat-prod 0640): the API's file; no separate worker file |
| Database role | `HYPERCHAT_DB_USER=hyperchat_app` (DML only) over the Unix socket, peer-mapped by `pg_ident.production.conf` (`hyperchat-prod → hyperchat_app`). No password, no migrator, owner, step-up or DEV mapping. The DEV user has no mapping on this cluster. |
| Network | No listening port or socket. Outbound HTTPS only: R2, Pusher, Telegram / Discord, and the paid audio providers only when enabled. `RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX` |
| Hardening | DEV's: `NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `PrivateDevices`, kernel / cgroup / clock / hostname protection, `RestrictNamespaces`, `RestrictSUIDSGID`, `LockPersonality`, `SystemCallArchitectures=native`, empty `CapabilityBoundingSet` and `AmbientCapabilities`, `UMask=0077`, `MemoryMax=1G`; writes nothing on disk (R2 and PostgreSQL only) |
| Stop / restart | `KillSignal=SIGTERM`, `TimeoutStopSec=60`; `Restart=always` after 3 s, at most 10 starts per 5 minutes |

### What it depends on
- **Migrations:** the release's schema (jobs 0011, realtime outbox 0012/0013, bots 0014/0015). Production is recorded
  at 0009, so the worker comes **with or after** the production migration to the release's head, never before.
- **Credentials** (all production-only, set on the server, never copied from DEV; each enabled only with approval;
  `api.env.production.example`):
  - R2 bucket and custom media domain: donation audio needs them (without R2 the worker does not take
    donation-audio jobs at all).
  - Pusher app(s) + `HYPERCHAT_REALTIME_ENABLED=true`: OBS alerts and live dashboard updates.
  - `HYPERCHAT_TTS_MODERATION_HASH_KEY` + `HYPERCHAT_AUDIO_PROVIDERS_ENABLED=true` + MiniMax / ElevenLabs / Sarvam keys:
    spoken alerts, sound effects, transcription.
  - Telegram / Discord bots + `HYPERCHAT_BOTS_ENABLED=true`: moderator notifications.

  With everything off (the template's defaults) the worker starts, logs what is not configured, and sends nothing
  anywhere. That is a final outcome, not a queue: pending realtime events are marked `skipped` and notification jobs
  finish as skipped (`bots_disabled`). Neither is delivered later when Pusher or the bots are enabled; only events
  and notifications created after enabling are sent.

### If the worker is stopped while the API runs
Work waits in PostgreSQL, within limits:
- **Donations and payments** complete as usual (the API and webhooks do that).
- **Realtime (OBS alerts, dashboard live updates)** is not published. Events stay `pending` in `realtime_outbox`
  until the worker returns; one older than its maximum age by then (10 minutes; `audio-now-playing` 30 s) is marked
  `expired` and never sent, so a stale alert is never shown late, but it is also never shown. This differs from
  realtime being **disabled** while the worker runs: then pending events are marked `skipped` at once and are not
  kept for later delivery.
- **Donation audio / TTS** is not generated; the jobs wait in `jobs` and run when the worker returns.
- **Moderator notifications** wait likewise and are sent when the worker returns (at least once: see Idempotency).
- **Transcription** requests are queued and answered later.

### Install (later, approved; nothing here was run)
1. Production API deployed on the target release, migrations at its head, `check_isolation.sh prod` all `OK`.
2. Credentials set in `/etc/hyperchat-prod/api.env` as approved (root, mode 0640 kept); everything else stays off.
3. `install -o root -g root -m 644 deploy/systemd/hyperchat-prod-worker.service /etc/systemd/system/` (from the
   same reviewed `<commit>` as the release); `systemctl daemon-reload`.
4. Import check as the service user: `sudo -u hyperchat-prod /opt/hyperchat-prod/current/venv/bin/python -c
   "import app.worker"`.
5. `systemctl enable --now hyperchat-prod-worker`.

### Release switches (API and worker together)
Same sequence as DEV ("Deploy a commit"): build the release; migrate; `ln -sfn` the new release to `current` (or
`release-trees.sh switch prod <commit>` once the 0054 processes are installed); then
`systemctl restart hyperchat-prod-api hyperchat-prod-worker`. The worker always runs the release `current` points
to, so after a restart both run the same code; never restart one without the other after a switch.
- **Stopping:** `systemctl stop hyperchat-prod-worker` sends SIGTERM. The worker stops claiming; running jobs get up
  to 50 s to finish, then are released (status `queued`, the interrupted attempt not counted). A claimed realtime
  batch is released at once. Unfinished work stays in PostgreSQL (subject to the realtime expiry above).
- **A crash or kill:** jobs and outbox rows keep their lease (jobs 3 minutes, outbox 30 s) and are
  claimed again after it expires; that counts as an attempt.

### Verification and logs
- `systemctl status hyperchat-prod-worker` (active, `NRestarts` 0); `journalctl -u hyperchat-prod-worker -n 100`.
- The first lines are `worker configuration` and `realtime configuration`: release, database label (must be the
  `PROD` label), concurrency, which providers / Pusher groups / bots are configured (names and booleans only, never
  keys), and `pusher_invalid` problems. Logs carry job and event ids, kinds, attempts and reason codes; never
  payloads, donor data, tokens or secrets.
- In the database (read-only, as `hyperchat_readonly`): `SELECT kind, status, count(*) FROM public.jobs GROUP BY 1, 2`
  and `SELECT status, count(*) FROM public.realtime_outbox WHERE created_at > now() - interval '1 hour' GROUP BY 1`:
  nothing `running` / `publishing` for long, `failed` only with a reason.
- **Troubleshooting:**
  - `database_disabled` at start: the environment file or the peer mapping is wrong.
  - Restarts every 3 s: the journal names the cause (a settings refusal, e.g. a test Razorpay key in production).
  - Realtime `skipped` with `pusher_not_configured`: a creator's Pusher group has no app.
  - Jobs never claimed: their handler is not built (no R2 means no donation audio).

### Rollback
- **Code:** point `current` back and `systemctl restart hyperchat-prod-api hyperchat-prod-worker` (same as the API).
- **Stop the worker only:** `systemctl disable --now hyperchat-prod-worker`. Safe at any time (above): jobs wait,
  realtime alerts stop, and alerts older than their maximum age when it returns are expired, not shown.
- **First install:** `systemctl disable --now hyperchat-prod-worker && rm /etc/systemd/system/hyperchat-prod-worker.service
  && systemctl daemon-reload`.
- **An integration that misbehaves:** set its switch back to `false` in `api.env` and restart **both** units (the API
  reads the same switches).

### Isolation checks
- `check_isolation.sh prod` now also checks `hyperchat-prod-worker.service`: root-owned, not group/other-writable,
  `User=hyperchat-prod`.
- The DEV files are never edited. Record their fingerprints before and compare after, as in the production section
  above.

### Idempotency (what a restart or crash can repeat)
- **Jobs:** a job is finished, retried or released only by the worker holding its lease (fenced on `locked_by`), so
  its result is never recorded twice. Its external work is not exactly-once: a crash after a provider call but
  before the result is recorded repeats the call on the next claim (e.g. a second TTS generation).
- **Moderator notifications:** at least once, not exactly once. Deliveries are recorded per donation and recipient
  (`ON CONFLICT DO NOTHING`, created `pending`, marked `sent` after the platform accepts the message), which
  prevents duplicate records and never re-sends a delivery already marked `sent`. A crash after Telegram / Discord
  accepted a message but before PostgreSQL marked it `sent` leaves it `pending`, and the retry sends it again: a
  moderator can see a duplicate.
- **Realtime:** at least once. A publish whose `published` write was lost is sent again with the same `event_id`,
  which the overlays deduplicate.

## Host maintenance interlock (deploy/maint; not installed)

One host lock instead of fixed guard windows: a maintenance operation (deploy, controlled restart, PostgreSQL
maintenance, nginx change, reboot) runs under `hyperchat-maint-lock run --wait 600 -- CMD` and holds
`/run/lock/hyperchat-maint.lock` exclusively (`hyperchat-maint-lock allow UNIT -- systemctl start UNIT`, inside the
run, lets its own pre/post-deploy units run inside the lock); every scheduled job (off-site, pgcheck, apt, certbot as
root; cleanup and rates as service users on `/run/lock/hyperchat-maint-jobs.lock`) runs behind `hyperchat-maint-jobwrap`
through a systemd drop-in, and `hyperchat-pgbackup.sh` re-runs itself through the wrapper because the S0-6 monitor pins
its unit. A job due during maintenance takes the lock shared and therefore waits, alerting through
`hyperchat-maint-alert@`: backups, off-site copies and security updates wait until the lock is free (never skipped),
the rest for a bounded time and then fail loudly, their next scheduled run covering them. The continuous financial jobs
(poster, payment monitors, invscan, settlement sync, worker) are paused and drained with
`hyperchat-maint-drain pause|resume` (timers stopped, running passes never interrupted, a bounded wait refuses with
nothing changed, exact state restore, a failed operation leaves them paused and alerts; the worker only as an opt-in,
SIGTERM-only step with a database-idle gate). Files, the per-job table, installation, verification and rollback:
[deploy/maint/README.md](maint/README.md); tests `backend/tests/maint/test_maint_interlock.py` and
`deploy/maint/tests/`. **The guard windows of every kit stay until the interlock has been installed on DEV,
overlap-tested there and the owner has approved replacing them** (analysis `MAINTENANCE-INTERLOCKS-ANALYSIS-20261214`,
owner approval of the repository work 2026-12-14).

## Isolation audit and the pg_hba fix (S0)
`pg_hba.conf` in this repository listed only migrator / app / worker / readonly until S0, and `setup_cluster.sh`
inserted the HyperChat line only once, so a cluster set up earlier keeps the old line: `hyperchat_lifecycle`
(migration 0023) and `hyperchat_auth` (0024) then fall through to the generic `local all all peer` rule, which has
no ident map, and cannot connect (admin sign-in and creator status changes fail). **Not applied to any server
yet; each step below needs approval.**

1. **Audit (read-only, safe):** from a root-only checkout of this commit,
   `bash deploy/check_isolation.sh dev` (and `prod`). Every line must be `OK`; a `FAIL` names the file or rule.
2. **Fix pg_hba [APPROVAL]:** `bash deploy/postgres/sync_pg_hba.sh deploy/postgres/pg_hba.conf
   /etc/postgresql/<ver>/<cluster>/pg_hba.conf | diff /etc/postgresql/<ver>/<cluster>/pg_hba.conf -` shows the
   change only (a HyperChat rule below a rule that shadows it is moved above it; include directives,
   continuation lines or two HyperChat rules are refused). To apply it, re-run `deploy/postgres/setup_cluster.sh <ver> <cluster> <port>` (it backs up
   `pg_hba.conf` to `pg_hba.conf.bak-<timestamp>`, installs the synced file and reloads; existing databases and
   the ident map are untouched). Rollback: copy the backup back, `pg_ctlcluster <ver> <cluster> reload`.
3. **pg_ident:** `setup_cluster.sh` syncs the cluster's map to its template on every run (`pg_ident.conf` for
   DEV, `pg_ident.production.conf` for production; step 6 of the production section); the audit checks that each API user maps to
   exactly `hyperchat_app`, `hyperchat_worker`, `hyperchat_lifecycle` and `hyperchat_auth`.
4. **Ownership:** a `FAIL` on the release tree or `api.env` is fixed with "Deploy a commit" step 3
   (`chown -R root:<service> …; chmod -R g+rX,g-w,o-rwx …`) and `chown root:<service> api.env; chmod 640`.
   The release tree must stay unwritable by the service users: S1 runs the step-up verifier from the same
   release under its own user.
5. Re-run the audit; it must print only `OK`.

## DEV migration rehearsal 0019 → 0028 (not run; every phase needs approval)
State verified read-only on 2026-10-23:
- **DEV:** release `229fe42381e2` at migration 0019.
- **Production:** release `940137070657` at 0009.
- **Not on any server:** the new roles, the KYC witness, the step-up verifier and the A3 backup changes.

The rehearsal runs in separately approved phases, with stop conditions and rollback by restore:
- **0:** inspection gaps;
- **A:** staging copy, release build (not switched), DEV witness. Nothing under `/usr/local/sbin`: that path is production's backup script;
- **B:** a DEV backup run from the staging copy with the DEV profile, and a disposable restore test;
- **C:** roles, pg_hba, pg_ident, `api.env`;
- **D:** migrations one revision at a time, fail-stop, and the gated release switch; on failure, only a stopped state and escalation;
- **E:** smoke, after a separate test-only PR brings the smoke suite to 0028;
- **F:** rollback by restore into a new database and a two-step rename.

The procedure is [`docs/operations/dev-rehearsal-0020-0028.md`](../docs/operations/dev-rehearsal-0020-0028.md). The
"Deploy a commit" steps above stay the building blocks; for 0020–0028 the rehearsal document governs, because the 0019
release cannot run on a 0024+ schema (code and schema switch together).

## Step-up verifier (S1, not deployed)
Install order, prerequisites and the operator tool are in [`docs/admin-stepup.md`](../docs/admin-stepup.md)
("Deployment sequence"):
- roles, pg_hba, pg_ident;
- migrations 0020–0028 on DEV (the rehearsal above) and 0010–0028 on production;
- PostgreSQL 15 verification: historical. It ran in CI on PostgreSQL 15 from #80 until 2026-12-09; PostgreSQL 17 is the only
  application version now (the PostgreSQL 15 binaries remain only for restoring retained historical backup sets).

Every step needs approval; `check_isolation.sh` audits the verifier once installed.

## Settlement sync (A5, migration 0099; not installed, DISABLED)

`hyperchat-settlement-sync.service` and `.timer` (`deploy/systemd/`) run `python -m app.ledger.settlement_sync` under
its own OS user `hyperchat-settle` and role `hyperchat_settle`. The pass reads settlements through the providers' APIs
(GET only) and never initiates a payment, refund, settlement, payout or transfer. The sync stays **disabled** until each
of these is separately approved by the owner (owner requirement 2026-12-14):

1. **Credentials.** A dedicated Razorpay key pair and a Stripe restricted key (`rk_`, read on Payouts and Balance
   transactions only), used by this unit and nothing else. A Razorpay key cannot be scoped read-only: the client only
   sends GETs, but the key itself could write.
2. **Worker isolation.** The unit, its user, role, release tree and env file as below; `check_isolation.sh` passes.
3. **IP restrictions.** Production provider API keys are IP allow-listed at the provider (mandatory for Razorpay; the
   Stripe restricted key too where Stripe offers it) to the production host's egress address only. No key is placed
   on the host before its allow-list is in force.
4. **Deployment.** The install and enable steps below.

Operator steps (not run; each needs the go above it):

1. Run `deploy/postgres/roles.sql` (creates `hyperchat_settle`) and install the updated `pg_hba.conf` and
   `pg_ident.conf` (the settle row) **before** the 0099 upgrade: the upgrade refuses without the role, and
   `check_isolation.sh` fails while `pg_hba` lacks it.
2. Create the user `hyperchat-settle`, the release tree `/opt/hyperchat-settle` (root:hyperchat-settle 0750) and
   `/etc/hyperchat-settle/settlement-sync.env` (0640 root:hyperchat-settle) from `deploy/settlement-sync.env.example`.
3. Confirm the provider IP allow-lists are in force (gate 3); only then write the keys into the env file.
4. Install the two units, run one pass by hand (`systemctl start hyperchat-settlement-sync.service`) and read its
   journal and the admin status view (`GET /api/v1/admin/ledger/settlements/sync`); then enable the timer.

Rollback: disable the timer and stop the service; remove the keys from the env file and revoke them at the provider.
The synced records are append-only evidence and stay.

## Administrators' history reader (migration 0114; not deployed)
`admin_closed_history()` belongs to `hyperchat_history`: NOLOGIN, SELECT on the 21 columns it reads, nothing else. To create
it, a migration must act as that role, so `roles.sql` grants one more membership (owner decision Q-87):
`hyperchat_history` to `hyperchat_owner`, `INHERIT FALSE, SET TRUE, ADMIN FALSE`. The payment verifier requires it from
0114 on and refuses it before. No runtime role can become the reader; `hyperchat_migrator` (root only) can, through
`hyperchat_owner`, as it can do everything the owner may. A membership belongs to the whole cluster, the head to one database, so the order matters.
No step below has a failure to ignore; if one fails, stop and go to "Undo".

**0114 needs PostgreSQL 16 or later.** Before 16 a membership has no `INHERIT FALSE` of its own, so `roles.sql` does not grant
it there. On a PostgreSQL 15 server 0114 stops and changes nothing; migrations before it stay applied.

1. With the **current** release, at the current head: `python -B -m app.payments.operator verify` and
   `bash deploy/check_isolation.sh <dev|prod>` give their usual result. Take the backup.
   **From here to step 5 run neither:** the current release's checks would report the new membership, and the new
   verifier refuses it while the database is below 0114.
2. Run the **new** commit's `deploy/postgres/roles.sql`. It only adds the role and the membership.
3. `alembic upgrade` to 0114 or later (root, peer-mapped to `hyperchat_migrator`). Without step 2, 0114 itself stops and
   changes nothing (migrations before it stay applied). If the upgrade stops below 0114 for any reason, use "Undo" from 2.
4. Switch to the new release.
5. With the **new** release and the new commit's script: the verifier and `check_isolation.sh` give the result of step 1.

**Undo**, in this order:
1. If 0114 is applied: `alembic downgrade 0113` with the new release. It refuses, changing nothing, once an account change
   is recorded. Then go forward, or restore the backup of step 1.
2. Run the **previous** commit's `roles.sql`. It revokes every membership it does not know, so this one too.
3. Switch back to the previous release. Its verifier and `check_isolation.sh` give the result of step 1.
   The role may stay (it holds nothing), or `DROP ROLE hyperchat_history`.

**Other databases of the cluster:** while the membership exists, the verifier reports it for every database below 0114. Migrate
them too, or do not judge them on this cluster. **Restores:** a set from 0114 on needs the new `roles.sql` first (the
restore stops at a missing role). After restoring an older set for real, do steps 2 and 3 of "Undo".

## Running commands against a server
After the nginx incident of 2026-10-28 ([record](../docs/operations/incident-2026-10-28-nginx-config.md)), every
remote command follows these rules (OPS-2, safeguards S1, S3 and S4):
- **Only reviewed script files.** Write the commands into a file, review it, and send it from Windows with
  `cmd /c 'ssh root@HOST "bash -s" < file'`. Never pass a command inline through PowerShell: Windows PowerShell 5.1
  drops embedded double quotes, which turned `-> $(readlink -f $f)` inside an `echo` into an output redirect.
- **No `>` text inside `echo` strings,** quoted or not. Print arrows and comparisons another way (`to`, `=`).
- **Lint every read-only script before sending it:** `python deploy/tools/readonly_lint.py <script>` must exit 0.
  It refuses redirects (except `2>&1`, `>&2`, `>/dev/null`), `tee`, `sed -i`, `mv`, `rm`, `cp`, `install`,
  `chmod`/`chown`, `systemctl` state changes, `nginx -s`, package managers, `truncate` and `dd of=`. A line ending
  in `# ro-lint: allow` is a reviewed exception, printed as `allowed`. It is static: writes hidden inside strings
  run later (`bash -c "…"`, `eval`) are not seen, so a script that runs such strings is not read-only by this check.
- **The nginx drift check runs locally:** `bash deploy/tools/nginx_drift_check.sh` prints `match`, `drift` or
  `unrecorded` for each file under `deploy/nginx/` against the recorded deployed fingerprints in
  `deploy/tools/nginx_fingerprints.txt`. `drift` is expected where the repository moved past the deployed version
  (since 2026-11-26 every recorded file matches). Running it on the host, and its `--nginx-test` flag
  (`nginx -t` of the installed configuration, as root), need separate approval.

## Rules
- Firewall (UFW): SSH (rate-limited), 80 and 443 only. PostgreSQL listens on localhost / Unix socket only.
- The API runs as `hyperchat` (DEV) / `hyperchat-prod` (production) and connects as `hyperchat_app`
  (DML only); migrations run as `hyperchat_migrator` (`SET ROLE hyperchat_owner`). Nothing uses the
  `postgres` superuser at runtime. The DEV user has no mapping on the production cluster.
- Secrets are generated on the server into `/etc/hyperchat/api.env` (DEV) or
  `/etc/hyperchat-prod/api.env` (production, never copied from DEV); they never go into Git or logs.
- **No bytecode from root inside a release:**
  - **The rule:** Python run as root from a release directory always runs with `PYTHONDONTWRITEBYTECODE=1`. That covers migrations (`alembic`), `app.cli`, the operator tools (`app.kyc.operator`, `app.stepup.operator`) and `app.backup.restore_check`.
  - **Why:** otherwise it writes root-owned `__pycache__` directories with mode 0755 after the release's `chmod`. Those give "other" access to the tree, and `check_isolation.sh` refuses them.
  - **The service users can't write bytecode** (the tree isn't writable by them), so their runs need nothing.
  - **Existing violations:** DEV (117 paths: the two application directories and 115 `__pycache__` directories) and production (5 `__pycache__` directories in the active release) were found read-only on 2026-10-24 (rehearsal Phase A). Correcting them is a separately approved change.
