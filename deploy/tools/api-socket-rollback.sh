#!/usr/bin/env bash
# Owner-run (root): undo api-socket-install.sh for one environment, back to the API on loopback TCP, from the backup
# the install made (security audit run-5, NV5-2). It restores exactly the backed-up unit and vhost (sha256-checked).
#
#   bash deploy/tools/api-socket-rollback.sh dev|prod /root/api-socket-backup-<env>-<UTC>            # precheck only
#   bash deploy/tools/api-socket-rollback.sh dev|prod /root/api-socket-backup-<env>-<UTC> --apply    # restore
#
# With --apply: stop the API and its socket, disable the socket, restore the unit and vhost, remove the socket unit,
# daemon-reload, start the API on TCP, nginx -t and reload, then check the local and public health.
# Rolling back reopens NV5-2 (any local OS user can reach the API on 127.0.0.1); it is for a failed switch.
set -euo pipefail

ENV_="${1:-}"; BK="${2:-}"; MODE="${3:-}"
case "$ENV_" in
  dev)  UNIT=hyperchat-api;      SITE=api.quicktestspace.site; PORT=8000 ;;
  prod) UNIT=hyperchat-prod-api; SITE=api.hyperchat.space;     PORT=8001 ;;
  *) echo "usage: $0 dev|prod <backup dir> [--apply]" >&2; exit 2 ;;
esac
case "$MODE" in "" | --apply) ;; *) echo "usage: $0 dev|prod <backup dir> [--apply]" >&2; exit 2 ;; esac
SYS=/etc/systemd/system
VHOST="/etc/nginx/sites-available/$SITE"
die() { echo "REFUSED: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "run as root"
case "$BK" in /root/api-socket-backup-"$ENV_"-*) ;; *) die "backup dir must be /root/api-socket-backup-$ENV_-<UTC>" ;; esac
[ -f "$BK/MANIFEST.sha256" ] && [ -f "$BK/$UNIT.service" ] && [ -f "$BK/$SITE" ] || die "incomplete backup $BK"
(cd "$BK" && sha256sum --quiet -c MANIFEST.sha256) || die "backup $BK does not match its manifest"
grep -qE -- "--port $PORT" "$BK/$UNIT.service" || die "$BK/$UNIT.service is not the TCP unit"
grep -qF "proxy_pass http://127.0.0.1:$PORT;" "$BK/$SITE" || die "$BK/$SITE does not proxy to 127.0.0.1:$PORT"
echo "PRECHECK OK: restore $ENV_ from $BK"
[ "$MODE" = --apply ] || { echo "nothing changed (add --apply to restore)"; exit 0; }

systemctl stop "$UNIT.service" || true
systemctl disable --now "$UNIT.socket" 2>/dev/null || true
install -o root -g root -m 644 "$BK/$UNIT.service" "$SYS/$UNIT.service"
rm -f "$SYS/$UNIT.socket"
systemctl daemon-reload
systemctl start "$UNIT.service"
install -o root -g root -m 644 "$BK/$SITE" "$VHOST"
nginx -t 2>/dev/null
systemctl reload nginx
for _ in 1 2 3 4 5 6 7 8 9 10; do curl -fsS --max-time 5 "http://127.0.0.1:$PORT/health" >/dev/null 2>&1 && break; sleep 1; done
echo "local:  $(curl -fsS --max-time 5 "http://127.0.0.1:$PORT/health")"
echo "public: $(curl -fsS --max-time 10 --resolve "$SITE:443:127.0.0.1" "https://$SITE/health")"
echo "ROLLED BACK: $ENV_ API on 127.0.0.1:$PORT again (NV5-2 open again)"
