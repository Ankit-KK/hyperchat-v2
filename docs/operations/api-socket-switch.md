# API socket switch (security audit run-5, NV5-2)

Moves each API from loopback TCP (`127.0.0.1:8000` DEV, `:8001` production) to its systemd Unix socket
(`/run/hyperchat-api.sock`, `/run/hyperchat-prod-api.sock`, `root:www-data 0660`). DEV and production shared one VPS
(until 2026-12-07), and every OS user on it shares 127.0.0.1. The DEV user, or anything running as it, could connect to production's port
and send its own `X-Forwarded-For`. That let it pick the address the sign-in limits, the other per-IP limits and the
audit records see. After the switch, only nginx (group www-data) and root can connect.

Owner-run, as root, each environment with its own approval. **DEV first; production later.**

## Before
1. **The release runs the middleware.** The environment's `current` release must contain `backend/app/core/proxy.py`
   (this PR or later). Deploy that release first, the usual way: on TCP the new middleware does nothing, so the
   release works before and after the switch. **Production today runs release 940137070657, which has no
   middleware.** Its switch waits until cutover deploys a release that has it. The script refuses earlier: an
   older release behind the socket would see every client as one unknown address, so all clients would share one
   rate-limit bucket.
2. **Every caller of the old port is updated.** The deploy packets' `api_healthy`, monitoring and cron jobs must use
   `curl -fsS --max-time 5 --unix-socket /run/hyperchat-api.sock http://localhost/health` (production:
   `/run/hyperchat-prod-api.sock`). The script refuses while it finds `127.0.0.1:<port>` in the systemd, cron,
   `/usr/local/{bin,sbin}`, backup and monitoring configuration.
3. **Outside the blocked UTC windows.** Not during 01:20-04:35, 05:15-05:50 or 16:00-16:35 (backups). The script
   refuses inside them.

## Run
From a copy of the reviewed commit's `deploy/` directory (`git archive <commit> deploy | tar -x -C /root/nv52`):

```
bash /root/nv52/deploy/tools/api-socket-install.sh dev            # precheck only: changes nothing
bash /root/nv52/deploy/tools/api-socket-install.sh dev --apply    # the switch
bash /root/nv52/deploy/check_isolation.sh dev                     # section 7 must be all OK
```

**What the precheck refuses:**
- a release without the middleware, or one that still treats a forwarded 127.0.0.1 as local (run-6 NV6-1);
- nginx not running as www-data;
- any user in group www-data (listed member or primary group) but www-data itself, or any process running as
  www-data that is not nginx;
- a remaining caller of the old port;
- an installed unit or vhost that differs from the reviewed one in anything but the listener lines;
- an API that is not healthy now.

**What `--apply` does:**
1. Backs up the unit and vhost to `/root/api-socket-backup-<env>-<UTC>/`, with `MANIFEST.sha256`.
2. Installs the socket and the new unit.
3. Restarts the API on the socket. The API is down for a few seconds here.
4. Checks the socket mode, the local health (release, environment) and that the old TCP port is closed.
5. Installs the vhost, runs `nginx -t` and reloads nginx.
6. Checks the public health through nginx (resolved to 127.0.0.1): exactly status and database status. Nginx
   appends 127.0.0.1 for this connection; a request nginx forwarded is never treated as local, so no release details
   (run-6 NV6-1: before that fix this step always failed and rolled the switch back).

Any failure restores the backup by itself and exits 1.

## Rollback
```
bash /root/nv52/deploy/tools/api-socket-rollback.sh dev /root/api-socket-backup-dev-<UTC>            # precheck
bash /root/nv52/deploy/tools/api-socket-rollback.sh dev /root/api-socket-backup-dev-<UTC> --apply
```

**What it restores:** exactly the backed-up unit and vhost, checked against the manifest.

**What it removes:** the socket unit.

**What it checks afterwards:** the local health over TCP and the public health.

Rolling back reopens NV5-2. Use it only for a failed or broken switch.

## Production
The same commands with `prod`, after cutover has deployed a release with the middleware and the owner has approved
this step separately. Production is the live API: report the precheck output before running `--apply`.
