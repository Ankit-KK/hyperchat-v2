#!/usr/bin/env bash
# Owner-run (root), with its own approval: move one environment's API from loopback TCP to its systemd Unix socket
# (security audit run-5, NV5-2). DEV first; production only after cutover has deployed a release that has
# app/core/proxy.py (the script refuses an older one).
#
#   bash deploy/tools/api-socket-install.sh dev|prod            # read-only precheck, changes nothing
#   bash deploy/tools/api-socket-install.sh dev|prod --apply    # the switch
#
# Run it from a checkout (or `git archive <commit> deploy`) of the reviewed commit: the unit, socket and vhost it
# installs are the ones next to it. What it does with --apply, in order:
#   1. backup: the installed API unit and vhost to /root/api-socket-backup-<env>-<UTC>/ with a sha256 manifest;
#   2. install <unit>.socket and the new <unit>.service (root:root 0644), daemon-reload;
#   3. stop the API (TCP), start and enable the socket, start the API on it (the API is down for these seconds);
#   4. check the socket (root:www-data 660), the local health (release, environment) and that the old port is closed;
#   5. install the new vhost, nginx -t, reload nginx, check the public health through nginx (resolved to 127.0.0.1):
#      exactly status and database status, since a request nginx forwarded is never local, even from 127.0.0.1.
# Any failure after step 1 restores the backup at once (api-socket-rollback.sh) and exits 1.
# Never in the blocked UTC windows (backups): 01:20-04:35, 05:15-05:50, 16:00-16:35.
set -euo pipefail

ENV_="${1:-}"; MODE="${2:-}"
case "$ENV_" in
  dev)  UNIT=hyperchat-api;      SITE=api.quicktestspace.site; PORT=8000; APP=/opt/hyperchat;      WANT_ENV=development ;;
  prod) UNIT=hyperchat-prod-api; SITE=api.hyperchat.space;     PORT=8001; APP=/opt/hyperchat-prod; WANT_ENV=production ;;
  *) echo "usage: $0 dev|prod [--apply]" >&2; exit 2 ;;
esac
case "$MODE" in "" | --apply) ;; *) echo "usage: $0 dev|prod [--apply]" >&2; exit 2 ;; esac
HERE="$(cd "$(dirname "$0")/.." && pwd)"   # the deploy/ directory of the reviewed commit
SOCK="/run/$UNIT.sock"
SYS=/etc/systemd/system
VHOST="/etc/nginx/sites-available/$SITE"

say() { echo "$*"; }
die() { echo "REFUSED: $*" >&2; exit 1; }

# ── prechecks (read-only) ────────────────────────────────────────────────────────────────────────────────────────
[ "$(id -u)" -eq 0 ] || die "run as root"
NOW=$((10#$(date -u +%H) * 60 + 10#$(date -u +%M)))
for w in "80 275" "315 350" "960 995"; do
  set -- $w
  if [ "$NOW" -ge "$1" ] && [ "$NOW" -lt "$2" ]; then die "inside a blocked UTC window (backups); try later"; fi
done
for f in "systemd/$UNIT.service" "systemd/$UNIT.socket" "nginx/$SITE.conf" "tools/api_socket_health.py"; do
  [ -f "$HERE/$f" ] || die "missing $HERE/$f (run from the reviewed commit's deploy/)"
done
grep -qxF "ListenStream=$SOCK" "$HERE/systemd/$UNIT.socket" || die "$UNIT.socket does not listen on $SOCK"
grep -qF -- "--fd 3" "$HERE/systemd/$UNIT.service" || die "$UNIT.service in $HERE is not the socket version"
grep -qF "proxy_pass http://unix:$SOCK:;" "$HERE/nginx/$SITE.conf" || die "$SITE.conf in $HERE does not proxy to $SOCK"
# The running release must decide the client address for a socket peer, or every client would share one bucket.
REL="$(readlink -f "$APP/current")"
grep -qF "class UnixSocketProxyHeaders" "$REL/backend/app/core/proxy.py" 2>/dev/null \
  && grep -qF "add_middleware(UnixSocketProxyHeaders)" "$REL/backend/app/main.py" \
  || die "release $(basename "$REL") has no app/core/proxy.py middleware: deploy a release with NV5-2 first"
# Step 5 needs a release that never treats a forwarded request as local (run-6 NV6-1); an older one always rolls back.
grep -qF "if forwarded(request.scope) or" "$REL/backend/app/routers/health.py" \
  || die "release $(basename "$REL") treats nginx's 127.0.0.1 hop as local: deploy a release with the run-6 NV6-1 fix"
getent group www-data >/dev/null || die "group www-data missing"
NGINX_USERS="$(ps -o user= -C nginx | sort -u | tr '\n' ' ')"
case " $NGINX_USERS " in *" www-data "*) ;; *) die "nginx workers do not run as www-data (found: ${NGINX_USERS:-none})" ;; esac
www_data_reach() {  # run-6: anyone but nginx who can open a root:www-data 0660 socket, over the WHOLE group
  local gid
  gid="$(getent group www-data | cut -d: -f3)"
  { getent group www-data | cut -d: -f4 | tr ',' '\n'                 # listed members
    getent passwd | awk -F: -v g="$gid" '$4 == g { print $1 }'        # www-data as the primary group
  } | grep -v -x -e '' -e www-data | sed 's/^/user in group www-data: /' || true
  ps -o comm= -u www-data 2>/dev/null | grep -vx nginx | sort -u | sed 's/^/process running as www-data: /' || true
}
REACH="$(www_data_reach)"
[ -z "$REACH" ] || die "only nginx may reach the API socket: $(echo $REACH)"
# Every host caller of the old port must already use the socket (the deploy checks, monitoring, cron).
CALLERS="$(grep -rlsE "127\.0\.0\.1:$PORT([^0-9]|$)|localhost:$PORT([^0-9]|$)" $SYS /etc/cron* /usr/local/bin /usr/local/sbin \
  /etc/hyperchat-backup /etc/hyperchat-monitor /root/bin 2>/dev/null | grep -v "/root/api-socket-backup-" || true)"
[ -z "$CALLERS" ] || die "these files still call 127.0.0.1:$PORT; switch them to --unix-socket $SOCK first: $(echo $CALLERS)"
# The installed unit and vhost must be the reviewed ones up to the listener lines, so nothing else changes silently.
[ -f "$SYS/$UNIT.service" ] || die "$SYS/$UNIT.service not installed"
[ -f "$VHOST" ] || die "$VHOST not installed"
[ ! -e "$SYS/$UNIT.socket" ] || die "$SYS/$UNIT.socket already installed (already switched? see check_isolation.sh $ENV_)"
as_reviewed_unit() {  # the installed (TCP) unit rewritten the way this change rewrites it
  sed -e "s|^After=network-online.target\$|After=network-online.target $UNIT.socket\n# NV5-2: the API listens only on $UNIT.socket (root:www-data 0660), never on TCP.\nRequires=$UNIT.socket|" \
      -e "s|^    --host 127.0.0.1 --port $PORT --workers 2 \\\\\$|    --fd 3 --workers 2 --no-proxy-headers \\\\|" \
      -e '/^    --proxy-headers --forwarded-allow-ips 127.0.0.1 \\$/d' \
      -e 's|only the user, paths, environment file and port differ|only the user, paths, environment file and socket differ|' "$1"
}
as_reviewed_vhost() {
  sed -e "s|proxy_pass http://127.0.0.1:$PORT;|proxy_pass http://unix:$SOCK:;|" \
      -e "1s|FastAPI on 127.0.0.1:$PORT)|FastAPI on the Unix socket $SOCK, NV5-2)|" "$1"
}
diff -u <(as_reviewed_unit "$SYS/$UNIT.service") "$HERE/systemd/$UNIT.service" >/dev/null \
  || die "$SYS/$UNIT.service differs from the reviewed unit beyond the listener (diff it against $HERE/systemd/$UNIT.service)"
diff -u <(as_reviewed_vhost "$VHOST") "$HERE/nginx/$SITE.conf" >/dev/null \
  || die "$VHOST differs from the reviewed vhost beyond proxy_pass (diff it against $HERE/nginx/$SITE.conf)"
local_health() { curl -fsS --max-time 5 --unix-socket "$SOCK" http://localhost/health; }
health_ok() { python3 -I -B "$HERE/tools/api_socket_health.py" "$@"; }  # never imports from the current directory
tcp_health() { curl -fsS --max-time 5 "http://127.0.0.1:$PORT/health"; }
public_health() { curl -fsS --max-time 10 --resolve "$SITE:443:127.0.0.1" "https://$SITE/health"; }
tcp_health >/dev/null || die "the API is not healthy on 127.0.0.1:$PORT now: fix that first"
say "PRECHECK OK: $ENV_ release $(basename "$REL"), nginx as www-data, unit and vhost match the reviewed files"
[ "$MODE" = --apply ] || { say "nothing changed (add --apply to switch)"; exit 0; }

# ── apply ────────────────────────────────────────────────────────────────────────────────────────────────────────
BK="/root/api-socket-backup-$ENV_-$(date -u +%Y%m%dT%H%M%SZ)"
install -d -m 700 "$BK"
cp -p "$SYS/$UNIT.service" "$BK/$UNIT.service"
cp -p "$VHOST" "$BK/$SITE"
(cd "$BK" && sha256sum "$UNIT.service" "$SITE" > MANIFEST.sha256)
say "backup: $BK"
restore() {
  echo "FAILED at: $1. Restoring the backup." >&2
  bash "$HERE/tools/api-socket-rollback.sh" "$ENV_" "$BK" --apply || echo "ROLLBACK ALSO FAILED: see $BK" >&2
  exit 1
}
install -o root -g root -m 644 "$HERE/systemd/$UNIT.socket" "$SYS/$UNIT.socket" || restore "install socket unit"
install -o root -g root -m 644 "$HERE/systemd/$UNIT.service" "$SYS/$UNIT.service" || restore "install service unit"
systemctl daemon-reload || restore "daemon-reload"
systemctl stop "$UNIT.service" || restore "stop $UNIT"
systemctl enable --now "$UNIT.socket" || restore "start $UNIT.socket"
systemctl start "$UNIT.service" || restore "start $UNIT"
[ "$(stat -c '%U:%G %a' "$SOCK")" = "root:www-data 660" ] || restore "socket is $(stat -c '%U:%G %a' "$SOCK")"
for _ in 1 2 3 4 5 6 7 8 9 10; do local_health >/dev/null 2>&1 && break; sleep 1; done
H="$(local_health)" || restore "local health on $SOCK"
health_ok local "$H" "$WANT_ENV" "$(basename "$REL")" || restore "local health says $H"
[ -z "$(ss -Hltn "sport = :$PORT")" ] || restore "something still listens on TCP $PORT"
install -o root -g root -m 644 "$HERE/nginx/$SITE.conf" "$VHOST" || restore "install vhost"
nginx -t 2>/dev/null || restore "nginx -t"
systemctl reload nginx || restore "reload nginx"
sleep 1
P="$(public_health)" || restore "public health through nginx"
health_ok public "$P" || restore "public health says $P"
say "SWITCHED: $ENV_ API on $SOCK (root:www-data 660), TCP $PORT closed, nginx -> unix:, public health ok"
say "local health: $H"
say "installed vhost (record it in deploy/tools/nginx_fingerprints.txt from this run): $(sha256sum "$VHOST" | cut -c1-8) $SITE.conf"
say "next: bash $HERE/check_isolation.sh $ENV_   (rollback: bash $HERE/tools/api-socket-rollback.sh $ENV_ $BK --apply)"
