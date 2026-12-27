#!/usr/bin/env bash
# RG-1: alert delivery and the payment monitor (migration 0054) each run from their own root-owned release tree, as
# the step-up verifier does. The API's tree (/opt/hyperchat[-prod], root:<API user> 0750) is closed to their OS users,
# and the API's group would also hand them api.env and the step-up socket, so they never get it.
#   /opt/hyperchat[-prod]-alerts/{releases/<id>,current}      root:hyperchat[-prod]-alerts 0750
#   /opt/hyperchat[-prod]-paymonitor/{releases/<id>,current}  root:hyperchat[-prod]-paymonitor 0750
#   /opt/hyperchat[-prod]-stripemon/{releases/<id>,current}   root:hyperchat[-prod]-stripemon 0750 (0088, W8): OPTIONAL,
#     copied, switched and verified with the others only once /opt/<tree> exists (its install is a separate owner go)
#   /opt/hyperchat[-prod]-ledger/{releases/<id>,current}      root:hyperchat[-prod]-ledger 0750 (ledger poster): OPTIONAL
#     in the same way
#   /opt/hyperchat[-prod]-settle/{releases/<id>,current}      root:hyperchat[-prod]-settle 0750 (settlement sync, 0099):
#     OPTIONAL in the same way
# Each release there is a copy of the API's releases/<id>, backend/ and venv/ only (no database/). The units run
# venv/bin/python -m app.<module>, never a console script: a copied script's shebang still names the API's tree.
# Run as root; it touches only these trees and the three `current` links.
#
#   release-trees.sh copy   dev|prod <id>   copy the API's releases/<id> into both trees (root:<group>, g+rX,g-w,o-rwx)
#                                           and prove each copy identical; an identical existing copy is kept
#   release-trees.sh switch dev|prod <id>   point the API's, alert delivery's and the monitor's `current` at
#                                           releases/<id> together. Refuses, changing nothing, unless both trees pass
#                                           `verify <id>`. Deploy and rollback alike (rollback: copy <previous>, then
#                                           switch <previous>)
#   release-trees.sh verify dev|prod [<id>] read-only. Both trees are root:<group> 0750, nothing in them is writable or
#                                           open to other, and each holds a copy identical to the API's releases/<id>.
#                                           Without <id>: the release the API's `current` names, and both trees'
#                                           `current` must name the same one
# Exit 0 = OK, 1 = refused / FAIL, 2 = usage. HYPERCHAT_CHECK_PREFIX / _OWNER / _PGROUP exist only for
# tests/test_deploy_release_trees.py and tests/test_deploy_alert_delivery.py (a fake root owned by the test user).
set -uo pipefail

usage() { echo "usage: $0 copy|switch dev|prod <release-id> | verify dev|prod [<release-id>]" >&2; exit 2; }
CMD="${1:-}"; ENV_="${2:-}"; ID="${3:-}"
case "$ENV_" in
  dev)  API=/opt/hyperchat;      TREES="hyperchat-alerts hyperchat-paymonitor hyperchat-rates hyperchat-invscan" ;;
  prod) API=/opt/hyperchat-prod; TREES="hyperchat-prod-alerts hyperchat-prod-paymonitor hyperchat-prod-rates hyperchat-prod-invscan" ;;
  *) usage ;;
esac
ID_RE='^[0-9a-f]{7,40}$'  # a commit prefix: never a path
case "$CMD" in
  copy | switch) [[ "$ID" =~ $ID_RE ]] || usage ;;
  verify) [ -z "$ID" ] || [[ "$ID" =~ $ID_RE ]] || usage ;;
  *) usage ;;
esac
P="${HYPERCHAT_CHECK_PREFIX:-}"
case "$ENV_" in dev) OPTIONAL="hyperchat-stripemon hyperchat-ledger hyperchat-settle" ;; prod) OPTIONAL="hyperchat-prod-stripemon hyperchat-prod-ledger hyperchat-prod-settle" ;; esac
for T in $OPTIONAL; do  # a tree not installed yet is no tree to deploy; once created it is held to every rule
  if [ -e "$P/opt/$T" ] || [ -L "$P/opt/$T" ]; then TREES="$TREES $T"; fi
done
OWNER="${HYPERCHAT_CHECK_OWNER:-root}"
grp() { echo "${HYPERCHAT_CHECK_PGROUP:-$1}"; }  # each tree's group is its OS user's own group, named like the tree
fail() { echo "FAIL  $1"; exit 1; }

release_ok() {  # release_ok DIR ID: DIR is a release of ID (backend/RELEASE says so) with a venv
  [ -d "$1/backend" ] && [ -d "$1/venv" ] && [ "$(cat "$1/backend/RELEASE" 2>/dev/null)" = "$2" ]
}
differences() {  # differences SRC DST: any difference in backend/ or venv/ (symlinks compared, never followed)
  diff -rq --no-dereference "$1/backend" "$2/backend" 2>&1
  diff -rq --no-dereference "$1/venv" "$2/venv" 2>&1
}
current_id() {  # current_id DIR: the release id DIR/current names, when it resolves to DIR/releases/<id>
  local link id
  link="$(readlink "$1/current")" || return 1
  link="${link%/}"; id="${link##*/}"
  [[ "$id" =~ $ID_RE ]] && [ "$(readlink -f "$1/current")" = "$(readlink -f "$1/releases/$id")" ] && echo "$id"
}
tree_problems() {  # tree_problems TREE GROUP: one line per problem with the tree's ownership and modes
  local t="$P/opt/$1" d
  for d in "$t" "$t/releases"; do
    if [ ! -d "$d" ] || [ -L "$d" ]; then
      echo "${d#"$P"} missing (create it once: install -d -o root -g $2 -m 750 /opt/$1 /opt/$1/releases; never mkdir -p)"
    elif [ "$(stat -c '%U:%G %a' "$d")" != "$OWNER:$2 750" ]; then
      echo "${d#"$P"} is $(stat -c '%U:%G %a' "$d") (want $OWNER:$2 750)"
    fi
  done
  [ ! -e "$t/current" ] || [ -L "$t/current" ] || echo "/opt/$1/current is not a symlink"
  [ -d "$t" ] || return 0
  # nothing the process user may write, nothing for "other", nothing outside its own group
  find "$t" ! -type l \( ! -user "$OWNER" -o ! -group "$2" -o -perm /0027 \) -printf '%p is %u:%g %m\n' 2>&1 |
    awk -v p="$P" 'index($0, p) == 1 { $0 = substr($0, length(p) + 1) } { print }'
}
problems() {  # problems ID: everything `verify ID` refuses, one line each
  local t
  release_ok "$P$API/releases/$1" "$1" || echo "$API/releases/$1 is not a release of $1 (backend/RELEASE, venv/)"
  for t in $TREES; do
    tree_problems "$t" "$(grp "$t")"
    if ! release_ok "$P/opt/$t/releases/$1" "$1"; then
      echo "/opt/$t/releases/$1 is not a release of $1 (copy it: $0 copy $ENV_ $1)"
    elif [ -n "$(differences "$P$API/releases/$1" "$P/opt/$t/releases/$1")" ]; then
      echo "/opt/$t/releases/$1 differs from $API/releases/$1"
    fi
  done
}

case "$CMD" in
  copy)
    SRC="$P$API/releases/$ID"
    release_ok "$SRC" "$ID" || fail "$API/releases/$ID is not a release of $ID: build the API's release first"
    for T in $TREES; do
      G="$(grp "$T")"; DST="$P/opt/$T/releases/$ID"
      OUT="$(tree_problems "$T" "$G")"; [ -z "$OUT" ] || fail "/opt/$T: $(printf '%s' "$OUT" | head -5 | tr '\n' ' ')"
      if [ -e "$DST" ] || [ -L "$DST" ]; then
        release_ok "$DST" "$ID" && [ -z "$(differences "$SRC" "$DST")" ] \
          || fail "/opt/$T/releases/$ID exists and differs from $API/releases/$ID: remove it (rm -rf), then copy again"
        echo "OK    /opt/$T/releases/$ID already identical to $API/releases/$ID (kept)"
        continue
      fi
      TMP="$P/opt/$T/releases/.copy-$ID"
      rm -rf -- "$TMP" && mkdir -- "$TMP" && cp -a -- "$SRC/backend" "$SRC/venv" "$TMP/" \
        && chown -hR "$OWNER:$G" "$TMP" && chmod -R g+rX,g-w,o-rwx "$TMP" \
        || { rm -rf -- "$TMP"; fail "copying $API/releases/$ID into /opt/$T failed"; }
      OUT="$(differences "$SRC" "$TMP")"
      [ -z "$OUT" ] || { rm -rf -- "$TMP"; fail "the copy in /opt/$T differs from the source: $OUT"; }
      mv -T -- "$TMP" "$DST" || { rm -rf -- "$TMP"; fail "could not move the copy into /opt/$T/releases/$ID"; }
      echo "OK    /opt/$T/releases/$ID copied from $API/releases/$ID ($OWNER:$G, g+rX,g-w,o-rwx)"
    done
    ;;
  switch)
    OUT="$(problems "$ID")"
    [ -z "$OUT" ] || fail "nothing switched: $(printf '%s' "$OUT" | head -5 | tr '\n' ' ')"
    for D in "$API" $(printf '/opt/%s ' $TREES); do
      BEFORE="$(readlink "$P$D/current" 2>/dev/null || echo none)"
      # rename(2) replaces the link atomically; a relative target stays inside the tree
      if ln -sfn "releases/$ID" "$P$D/current.new" && mv -Tf -- "$P$D/current.new" "$P$D/current"; then
        echo "OK    $D/current -> releases/$ID (was $BEFORE)"
      else
        rm -f -- "$P$D/current.new"
        fail "$D/current could not be switched; the links above this line already were: switch them back"
      fi
    done
    echo "      now restart what runs: the API and worker, and alert delivery if enabled (deploy/README.md)"
    ;;
  verify)
    if [ -z "$ID" ]; then
      ID="$(current_id "$P$API")" || fail "$API/current does not name a release under $API/releases/"
      for T in $TREES; do
        GOT="$(current_id "$P/opt/$T")" || GOT="none"
        [ "$GOT" = "$ID" ] || fail "/opt/$T/current is $GOT but the API runs $ID: the releases differ (switch them together)"
      done
    fi
    OUT="$(problems "$ID")"
    [ -z "$OUT" ] || fail "$(printf '%s' "$OUT" | head -5 | tr '\n' ' ')"
    echo "OK    /opt/$(echo $TREES | sed 's/ / and \/opt\//g') hold release $ID, identical to $API/releases/$ID, root-owned and closed to other"
    ;;
esac
