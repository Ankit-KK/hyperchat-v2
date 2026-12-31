#!/usr/bin/env bash
# Migration 0054 deploy coupling (coordinator 2026-11-30): from 0054 on, the worker no longer sends operator alerts;
# only hyperchat[-prod]-alert-delivery does. A database at 0054 or later without that unit running means no alert
# reaches anyone. Run as root on the server; it changes nothing. Exit 0 = OK, 1 = refuse / FAIL, 2 = usage.
#
#   bash deploy/tools/check-alert-delivery.sh pre  dev|prod <release-id>   before `alembic upgrade` to 0054 or later:
#        the delivery unit and its environment file are installed (enabled or not), so it starts in the same window,
#        and the release being deployed is already copied, intact, into the alert delivery and payment monitor trees
#        (RG-1, deploy/tools/release-trees.sh verify <env> <release-id>). When the unit takes its bot token as the
#        systemd credential discord-bot-token (DEV drop-in payment-alert-bot.conf), that file is root:root 0600 and
#        neither the env file nor the unit sets HYPERCHAT_DISCORD_BOT_TOKEN
#   bash deploy/tools/check-alert-delivery.sh post dev|prod   after the upgrade (and at any time): the database head is
#        below 0054, or the API, alert delivery and payment monitor run the same, intact release, the delivery unit is
#        active and the journal of its present start says "alert notifier started": the process logs that line only once
#        its start check (HYPERCHAT_ALERT_DISCORD_BOT_ID) has passed, or at once when no bot id is set. It waits up to
#        15 seconds for the line. It needs HYPERCHAT_LOG_LEVEL=INFO and a journal that still holds the start
#
# The release steps (deploy/README.md, docs/operations/launch-gate-0054.md) run `pre` before migrating and `post`
# after starting the unit; a FAIL stops the release. HYPERCHAT_CHECK_SYSTEMCTL / _JOURNALCTL / _PSQL / _PREFIX /
# _OWNER / _ROOTGROUP / _WAIT exist only for tests/test_deploy_alert_delivery.py.
set -uo pipefail

MODE="${1:-}"; ENV_="${2:-}"; RELEASE_ID="${3:-}"
TREES_TOOL="$(dirname "$0")/release-trees.sh"
case "$ENV_" in
  dev)  UNIT=hyperchat-alert-delivery;      ENVFILE=/etc/hyperchat-alerts/alert-delivery.env;      PORT=5433; DB=hyperchat_dev ;;
  prod) UNIT=hyperchat-prod-alert-delivery; ENVFILE=/etc/hyperchat-prod-alerts/alert-delivery.env; PORT=5432; DB=hyperchat ;;
  *) echo "usage: $0 pre dev|prod <release-id> | post dev|prod" >&2; exit 2 ;;
esac
[ "${1:-}" != pre ] || [ -n "$RELEASE_ID" ] || { echo "usage: $0 pre dev|prod <release-id>" >&2; exit 2; }
SYSTEMCTL="${HYPERCHAT_CHECK_SYSTEMCTL:-systemctl}"
JOURNALCTL="${HYPERCHAT_CHECK_JOURNALCTL:-journalctl}"
PSQL="${HYPERCHAT_CHECK_PSQL:-psql}"
P="${HYPERCHAT_CHECK_PREFIX:-}"
OWNER="${HYPERCHAT_CHECK_OWNER:-root}"
ROOTGROUP="${HYPERCHAT_CHECK_ROOTGROUP:-root}"

fail() { echo "FAIL  $1"; exit 1; }  # every check fails closed: "could not check" is never OK
if [ "$MODE" = pre ] || [ "$MODE" = post ]; then
  command -v "$SYSTEMCTL" >/dev/null 2>&1 || fail "systemctl ($SYSTEMCTL) is not available: cannot check $UNIT.service"
fi

case "$MODE" in
  pre)
    OUT="$("$SYSTEMCTL" cat "$UNIT.service" 2>/dev/null)"; RC=$?
    if [ "$RC" -ne 0 ] || [ -z "$OUT" ]; then
      fail "$UNIT.service is not installed (or systemctl could not read it): do not apply migration 0054 without it (alerts would reach nobody)"
    fi
    if [ ! -f "$P$ENVFILE" ] || [ ! -r "$P$ENVFILE" ] || [ ! -s "$P$ENVFILE" ]; then
      fail "$ENVFILE is missing, unreadable or empty: the delivery unit cannot start (deploy/alert-delivery.env.example)"
    fi
    grep -qx 'HYPERCHAT_DB_USER=hyperchat_alertdelivery' "$P$ENVFILE" \
      || fail "$ENVFILE does not set HYPERCHAT_DB_USER=hyperchat_alertdelivery: the delivery unit refuses any other role"
    # The bot token as a systemd credential (DEV drop-in payment-alert-bot.conf): its file is root-only and no
    # environment token is left beside it (the process would refuse to start). Only stat, never the file's content.
    CREDS="$(printf '%s\n' "$OUT" | sed -n 's/^[[:space:]]*LoadCredential[[:space:]]*=[[:space:]]*discord-bot-token://p')"
    if [ -n "$CREDS" ]; then
      while IFS= read -r SRC; do
        case "$SRC" in /*) ;; *) fail "LoadCredential discord-bot-token is not an absolute file path" ;; esac
        { [ -f "$P$SRC" ] && [ ! -L "$P$SRC" ]; } || fail "$SRC (the discord-bot-token credential) is missing or not a regular file"
        CMODE="$(stat -c '%U:%G %a' "$P$SRC")"
        [ "$CMODE" = "$OWNER:$ROOTGROUP 600" ] || fail "$SRC is $CMODE (want $OWNER:$ROOTGROUP 600)"
      done <<<"$CREDS"
      ! grep -Eiq '^[[:space:]]*(export[[:space:]]+)?HYPERCHAT_DISCORD_BOT_TOKEN[[:space:]]*=' "$P$ENVFILE" \
        || fail "$ENVFILE sets HYPERCHAT_DISCORD_BOT_TOKEN beside the discord-bot-token credential: remove that line (the unit refuses to start with both)"
      ! printf '%s\n' "$OUT" | grep -Eiq '^[[:space:]]*Environment[[:space:]]*=.*HYPERCHAT_DISCORD_BOT_TOKEN' \
        || fail "$UNIT.service sets HYPERCHAT_DISCORD_BOT_TOKEN in Environment= beside the discord-bot-token credential"
      echo "OK    discord-bot-token credential: root-only file, no environment token"
    fi
    # RG-1: the units run from their own trees; a release missing there is a unit that cannot start
    OUT="$(bash "$TREES_TOOL" verify "$ENV_" "$RELEASE_ID" 2>&1)"; RC=$?
    [ "$RC" -eq 0 ] || fail "release $RELEASE_ID is not ready in the alert delivery / payment monitor trees: ${OUT#FAIL  }"
    echo "OK    $UNIT.service and $ENVFILE are installed and release $RELEASE_ID is in its tree: migrate, then switch and start the unit in the same window"
    ;;
  post)
    HEAD="$("$PSQL" -X -q -p "$PORT" -d "$DB" -U hyperchat_readonly -tAc "SELECT version_num FROM public.alembic_version" 2>/dev/null)"
    if ! [[ "$HEAD" =~ ^[0-9]{4}$ ]]; then
      echo "FAIL  the database head could not be read"
      exit 1
    fi
    if [ "$HEAD" \< "0054" ]; then
      echo "OK    database head $HEAD is before 0054: the worker still delivers alerts"
      exit 0
    fi
    OUT="$(bash "$TREES_TOOL" verify "$ENV_" 2>&1)"; RC=$?
    [ "$RC" -eq 0 ] || fail "database head $HEAD but the API, alert delivery and payment monitor releases do not match: ${OUT#FAIL  }"
    for ((LEFT = ${HYPERCHAT_CHECK_WAIT:-15}; ; LEFT--)); do
      "$SYSTEMCTL" is-active --quiet "$UNIT.service" \
        || fail "database head $HEAD but $UNIT.service is not active: no operator alert reaches anyone"
      # active is not enough: the process stays up, sending nothing, while Discord cannot confirm its bot
      START="$("$SYSTEMCTL" show -p InvocationID --value "$UNIT.service" 2>/dev/null)"
      [[ "$START" =~ ^[0-9a-f]{32}$ ]] || fail "$UNIT.service is active but its present start could not be identified"
      LOG="$("$JOURNALCTL" -q --no-pager -o cat "_SYSTEMD_INVOCATION_ID=$START" 2>/dev/null)" \
        || fail "$UNIT.service is active but its journal could not be read"
      if [[ "$LOG" == *'"msg": "alert notifier started"'* ]]; then
        echo "OK    database head $HEAD and $UNIT.service is active and has passed its start check"
        exit 0
      fi
      [ "$LEFT" -gt 0 ] || break
      sleep 1
    done
    if [[ "$LOG" == *'"msg": "alert delivery waits:'* ]]; then
      fail "$UNIT.service is active but waits for Discord to confirm its bot: no alert is being sent yet"
    fi
    fail "$UNIT.service is active but its journal does not show that it passed its start check: run this again; if it stays so, check HYPERCHAT_LOG_LEVEL=INFO, or restart the unit when the journal no longer holds its start"
    ;;
  *) echo "usage: $0 pre dev|prod <release-id> | post dev|prod" >&2; exit 2 ;;
esac
