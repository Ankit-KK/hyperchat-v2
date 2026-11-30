#!/usr/bin/env bash
# Migration 0054 deploy coupling (coordinator 2026-11-30): from 0054 on, the worker no longer sends operator alerts;
# only hyperchat[-prod]-alert-delivery does. A database at 0054 or later without that unit running means no alert
# reaches anyone. Run as root on the server; it changes nothing. Exit 0 = OK, 1 = refuse / FAIL, 2 = usage.
#
#   bash deploy/tools/check-alert-delivery.sh pre  dev|prod   before `alembic upgrade` to 0054 or later: the delivery
#        unit and its environment file are installed (enabled or not), so it starts in the same window
#   bash deploy/tools/check-alert-delivery.sh post dev|prod   after the upgrade (and at any time): the database head is
#        below 0054, or the delivery unit is active
#
# The release steps (deploy/README.md, docs/operations/launch-gate-0054.md) run `pre` before migrating and `post`
# after starting the unit; a FAIL stops the release. HYPERCHAT_CHECK_SYSTEMCTL / _PSQL / _PREFIX exist only for
# tests/test_deploy_alert_delivery.py.
set -uo pipefail

MODE="${1:-}"; ENV_="${2:-}"
case "$ENV_" in
  dev)  UNIT=hyperchat-alert-delivery;      ENVFILE=/etc/hyperchat-alerts/alert-delivery.env;      PORT=5433; DB=hyperchat_dev ;;
  prod) UNIT=hyperchat-prod-alert-delivery; ENVFILE=/etc/hyperchat-prod-alerts/alert-delivery.env; PORT=5432; DB=hyperchat ;;
  *) echo "usage: $0 pre|post dev|prod" >&2; exit 2 ;;
esac
SYSTEMCTL="${HYPERCHAT_CHECK_SYSTEMCTL:-systemctl}"
PSQL="${HYPERCHAT_CHECK_PSQL:-psql}"
P="${HYPERCHAT_CHECK_PREFIX:-}"

case "$MODE" in
  pre)
    if ! "$SYSTEMCTL" cat "$UNIT.service" >/dev/null 2>&1; then
      echo "FAIL  $UNIT.service is not installed: do not apply migration 0054 without it (alerts would reach nobody)"
      exit 1
    fi
    if [ ! -f "$P$ENVFILE" ]; then
      echo "FAIL  $ENVFILE is missing: the delivery unit cannot start (deploy/alert-delivery.env.example)"
      exit 1
    fi
    echo "OK    $UNIT.service and $ENVFILE are installed: migrate, then start the unit in the same window"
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
    if "$SYSTEMCTL" is-active --quiet "$UNIT.service"; then
      echo "OK    database head $HEAD and $UNIT.service is active"
    else
      echo "FAIL  database head $HEAD but $UNIT.service is not active: no operator alert reaches anyone"
      exit 1
    fi
    ;;
  *) echo "usage: $0 pre|post dev|prod" >&2; exit 2 ;;
esac
