#!/usr/bin/env bash
# deploy/tools/restore-services.sh with the real systemd of a throw-away machine: that `start` runs in a service of its
# own, that systemd cleans up after it however it ends, and that the lock holds. The units are made here: a small HTTP
# answer for the API and a sleeping worker. PostgreSQL is a stand-in. Run as root on a CI runner only:
#
#   sudo env HYPERCHAT_THROWAWAY_HOST=1 bash tests/e2e/restore_start_service.sh
set -uo pipefail

[ "${HYPERCHAT_THROWAWAY_HOST:-}" = 1 ] && [ "$(id -u)" -eq 0 ] || { echo "only as root on a throw-away machine" >&2; exit 2; }
[ -d /run/systemd/system ] || { echo "FAIL  systemd does not run here"; exit 1; }  # never skipped
for used in /etc/hyperchat /var/lib/hyperchat-restore /etc/systemd/system/hyperchat-*; do
  [ ! -e "$used" ] || { echo "REFUSED: $used exists, so this is not a throw-away machine" >&2; exit 2; }
done
TOOL="$(cd "$(dirname "$0")/../.." && pwd)/deploy/tools/restore-services.sh"
W="$(mktemp -d /tmp/restore-start.XXXXXX)"
MARK=/var/lib/hyperchat-restore/dev.starting
OID=16500
systemctl --version | head -n 1

cleanup() {
  systemctl unset-environment PATH
  systemctl stop hyperchat-api.service hyperchat-worker.service 2> /dev/null
  rm -rf /etc/hyperchat /var/lib/hyperchat-restore /etc/systemd/system/hyperchat-* "$W"
  find /etc/systemd/system -name 'hyperchat-*' -delete
  systemctl daemon-reload
}
trap cleanup EXIT

mkdir -p "$W/bin" /etc/hyperchat
printf 'HYPERCHAT_DB_%s\n' HOST=/var/run/postgresql PORT=5433 NAME=hyperchat_dev USER=hyperchat_app > /etc/hyperchat/api.env
cat > "$W/bin/sudo" <<'PY'
#!/usr/bin/python3
import json, subprocess, sys
question = sys.argv[-1]
up = subprocess.run(["systemctl", "is-active", "-q", "hyperchat-api.service"]).returncode == 0
if "system_identifier" in question:
    print(json.dumps({"server": "7", "databases": [{"name": "hyperchat_dev", "oid": 16500, "belongs": True, "closed": False,
                                                    "connected": ["hyperchat_app"] if up else []}]}))
elif "to_regclass" in question:
    tables = ["alembic_version", "sessions", "users", "streamers", "donations", "payment_webhook_events"]
    print(json.dumps({"oid": 16500, "tables": ["public." + t for t in tables], "sessions": 1, "rows": ["users"]}))
elif up:
    print("hyperchat_app 16500")
PY
cat > "$W/api.py" <<'PY'
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, HTTPServer
class Answer(BaseHTTPRequestHandler):
    def do_GET(self):
        if os.path.exists(sys.argv[1] + "/slow"):
            time.sleep(3)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"status": "ok", "release": "x", "database": {"status": "ok"}}).encode())
HTTPServer(("127.0.0.1", 8000), Answer).serve_forever()
PY
chmod -R go+rX "$W" && chmod 755 "$W/bin/sudo"
unit() { printf '[Unit]\nDescription=test\n[Service]\nEnvironmentFile=/etc/hyperchat/api.env\nExecStart=%s\nRestart=always\n%s\n[Install]\nWantedBy=multi-user.target\n' "$2" "${3:-}" > "/etc/systemd/system/hyperchat-$1.service"; }
unit api "/usr/bin/python3 $W/api.py $W --port 8000"
unit worker "/usr/bin/sleep infinity" SuccessExitStatus=1
export PATH="$W/bin:$PATH"
systemctl set-environment "PATH=$PATH"  # the service of `start` has systemd's environment, not this one
systemctl daemon-reload
systemctl enable --now hyperchat-api.service hyperchat-worker.service
for _ in $(seq 50); do curl -fsS -o /dev/null http://127.0.0.1:8000/health 2> /dev/null && break; sleep 0.2; done

FAILED=0
is() {  # is <what> <command...>
  local what="$1"; shift
  if "$@" > "$W/log" 2>&1; then echo "ok    $what"; else echo "FAIL  $what"; tail -n 60 "$W/log"; FAILED=1; fi
}
tool() { bash "$TOOL" dev "$@"; }
says() { grep -q "$1" "$W/out" || { cat "$W/out"; return 1; }; }
is_down() { tool check && [ ! -e "$MARK" ] && ! systemctl is-active hyperchat-api.service hyperchat-worker.service; }
begun() { for _ in $(seq 300); do [ ! -e "$MARK" ] || return 0; sleep 0.1; done; return 1; }
gone() { for _ in $(seq 600); do [ "$(systemctl show -p ActiveState --value hyperchat-restore-start-dev.service)" != inactive ] || return 0; sleep 0.1; done; return 1; }
typed() { setsid bash "$TOOL" dev start $OID > "$W/out" 2>&1 & TYPED=$!; }

is "look: a stop would know the database" tool look
is "stop" tool stop
is "everything is down" is_down
systemctl start hyperchat-worker.service hyperchat-api.service > /dev/null 2>&1
sleep 1
is "a typed start does nothing under the lock" is_down

touch "$W/slow"  # the API does not answer: the start is held up between unlocking and enabling
typed; is "a start is under way" begun
sleep 1; systemctl kill -s KILL hyperchat-restore-start-dev.service; wait "$TYPED"
is "killed: systemd locked and stopped again" is_down
is "killed: and it says so" says "NOT STARTED: dev is locked and stopped"

timeout -s INT 20 bash "$TOOL" dev start $OID > "$W/out" 2>&1
is "interrupted: it was under way" says "health, attempt 1 of 10"
is "interrupted: locked and stopped again" is_down
is "interrupted: and it says so" says "NOT STARTED: dev is locked and stopped"

typed; is "a start is under way" begun
sleep 1; kill -s HUP "$TYPED"; wait "$TYPED"
is "terminal closed: locked and stopped again" is_down

typed; is "a start is under way" begun
rm "$W/slow"; kill -s KILL "$TYPED"; wait "$TYPED" 2> /dev/null
is "the typed command killed: the service goes on to its end" gone
is "the typed command killed: the same start confirms it" tool start $OID
is "the API runs, and is enabled" systemctl is-enabled hyperchat-api.service
is "the worker waits for its turn" test "$(systemctl is-active hyperchat-worker.service)" = inactive
systemctl enable --now hyperchat-worker.service 2> /dev/null
tool start $OID > "$W/out" 2>&1
is "complete" says "^COMPLETE"

is "stop again" tool stop
is "start" tool start $OID
is "typed without its service, the inner part is refused" test "$(tool unlocking $OID 1 > /dev/null 2>&1; echo $?)" = 2

# a service that hangs: the same two settings, with a short limit
systemd-run --unit=hyperchat-restore-hangs --collect --wait -p RuntimeMaxSec=2 -p "ExecStopPost=/usr/bin/touch $W/cleaned" \
  /usr/bin/sleep 600 > /dev/null 2>&1
is "a service that takes too long is ended and cleaned up after" test -e "$W/cleaned"

[ $FAILED -eq 0 ] && echo "restore start service: PASS"
exit $FAILED
