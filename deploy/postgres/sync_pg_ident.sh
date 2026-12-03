#!/usr/bin/env bash
# Print <pg_ident.conf> with its "hyperchat" map made EXACTLY the template's (Strix run 13). Changes no file.
#   sync_pg_ident.sh <template> <pg_ident.conf>
#
# A template line missing from the cluster is added, a "hyperchat" line the template does not hold is removed
# (e.g. the DEV user's lines on the production cluster), and none is ever duplicated: the map's lines are written
# once, in template order, where the first "hyperchat" line was (appended when there was none). Lines are compared
# on their three fields, so spacing does not matter. Every other line (other maps, comments) is kept as it is.
# Fails closed (exit 1, nothing printed) on include directives, which this script cannot see into.
set -euo pipefail

TEMPLATE="$1"; CURRENT="$2"
MAP="$(awk '!/^[[:space:]]*(#|$)/ {
  if ($1 != "hyperchat" || NF != 3) { print "template line " NR " is not a hyperchat map line" > "/dev/stderr"; exit 1 }
  key = $1 " " $2 " " $3; if (!(key in seen)) { seen[key] = 1; print key } }' "$TEMPLATE")"
[ -n "$MAP" ] || { echo "template holds no hyperchat map line" >&2; exit 1; }

awk -v map="$MAP" '
  { row[NR] = $0; t = $0; sub(/#.*/, "", t); split(t, f) }
  f[1] ~ /^include/ { print "pg_ident.conf: line " NR ": include directives are not supported" > "/dev/stderr"; bad = 1; exit 1 }
  f[1] == "hyperchat" { if (!at) at = NR; drop[NR] = 1 }
  END {
    if (bad) exit 1
    for (i = 1; i <= NR; i++) {
      if (i == at) print map
      if (!(i in drop)) print row[i]
    }
    if (!at) print map
  }' "$CURRENT"
