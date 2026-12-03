#!/usr/bin/env bash
# Print <pg_hba.conf> with the HyperChat rules from <template> placed where they take effect. Changes no file.
#   sync_pg_hba.sh <template> <pg_hba.conf>
#
# The template holds one HyperChat rule ("map=hyperchat") and the terminal "reject" rules (Strix run 13).
# PostgreSQL uses the FIRST matching rule, so the HyperChat rule must precede every "local" rule that could
# match one of its roles: a user column of "all", a "+group" or "@file" reference, or a HyperChat role name.
# An existing HyperChat rule that already precedes all of them is replaced in place; one below such a rule is
# moved directly above the first of them; without one, the rule is inserted there. The terminal rules always end
# the file: an existing copy of one (same fields) after the last other rule is removed and the set appended, so a
# re-run never duplicates them; a copy above other rules is an operator's own and is refused, never moved. Every other line (rules and comments) is kept as it is. Fails closed (exit 1, nothing printed) on more
# than one HyperChat rule, include directives or line continuations (rules this script cannot order), when there
# is neither a HyperChat rule nor a local rule to place it above, or when the first local rule that matches user
# postgres is not one that admits it (postgres must never reach the terminal reject).
set -euo pipefail

TEMPLATE="$1"; CURRENT="$2"
RULES="$(grep -v '^#' "$TEMPLATE" | grep -v '^[[:space:]]*$')"
LINE="$(printf '%s\n' "$RULES" | grep -E 'map=hyperchat([[:space:]]|$)' || true)"
TERMINAL="$(printf '%s\n' "$RULES" | grep -vE 'map=hyperchat([[:space:]]|$)' || true)"
[ -n "$LINE" ] && [ "$(printf '%s\n' "$LINE" | wc -l)" -eq 1 ] || { echo "template must hold exactly one HyperChat rule" >&2; exit 1; }
[ -z "$TERMINAL" ] || ! printf '%s\n' "$TERMINAL" | awk '$NF != "reject"' | grep -q . \
  || { echo "template: every rule but the HyperChat one must be a terminal reject rule" >&2; exit 1; }

TERMINAL="$TERMINAL" awk -v line="$LINE" '
  function competes(users,   list, k, m, u) {  # could this user column match one of the HyperChat roles?
    m = split(users, list, ",")
    for (k = 1; k <= m; k++) {
      u = list[k]; gsub(/"/, "", u)
      if (u == "all" || u ~ /^[+@]/ || u in want) return 1
    }
    return 0
  }
  function postgres_first(users,   list, k, m, u) {  # does this user column match postgres (first match decides)?
    m = split(users, list, ",")
    for (k = 1; k <= m; k++) { u = list[k]; gsub(/"/, "", u); if (u == "all" || u == "postgres" || u ~ /^[+@]/) return 1 }
    return 0
  }
  function norm(s,   g) { sub(/#.*/, "", s); g = s; gsub(/[[:space:]]+/, " ", g); sub(/^ /, "", g); sub(/ $/, "", g); return g }
  function die(msg) { print "pg_hba.conf: " msg > "/dev/stderr"; failed = 1; exit 1 }
  BEGIN {
    split(line, lf); m = split(lf[3], lr, ","); for (k = 1; k <= m; k++) want[lr[k]] = 1
    nt = split(ENVIRON["TERMINAL"], term, "\n"); for (k = 1; k <= nt; k++) if (term[k] != "") terminal[norm(term[k])] = 1
  }
  { row[NR] = $0; t = $0; sub(/#.*/, "", t) }
  t ~ /^[[:space:]]*$/ { next }
  { c = t; sub(/[[:space:]]+$/, "", c) }
  substr(c, length(c)) == "\\" { die("line " NR ": continuation lines are not supported") }
  { split(t, f) }
  f[1] ~ /^include/ { die("line " NR ": include directives are not supported") }
  norm(t) in terminal { drop[NR] = 1; next }  # a copy of a terminal rule: re-appended at the end
  { lastrule = NR }
  t ~ /map=hyperchat([[:space:]]|$)/ {
    if (hc) die("more than one HyperChat rule (lines " hc " and " NR ")")
    hc = NR; next
  }
  f[1] == "local" && !pg && postgres_first(f[3]) {
    pg = NR
    if (f[4] == "reject" || f[3] ~ /^[+@]/) die("line " NR ": the first local rule for user postgres does not admit it")
  }
  f[1] == "local" && !first && competes(f[3]) { first = NR }
  END {
    if (failed) exit 1
    if (!hc && !first) { print "pg_hba.conf: no HyperChat rule and no local rule to place it above" > "/dev/stderr"; exit 1 }
    if (!pg) { print "pg_hba.conf: no local rule admits user postgres before the terminal reject" > "/dev/stderr"; exit 1 }
    for (i in drop) if (i + 0 < lastrule) {  # keys are strings: compare as numbers  # a reject of the operator above other rules: moving it would open them
      print "pg_hba.conf: line " i " is a reject rule above other rules; not moving it" > "/dev/stderr"; exit 1 }
    in_place = hc && (!first || hc < first)
    for (i = 1; i <= NR; i++) {
      if (i in drop) continue
      if (i == hc) { if (in_place) print line; continue }
      if (i == first && !in_place) print line
      print row[i]
    }
    for (k = 1; k <= nt; k++) if (term[k] != "") print term[k]
  }
' "$CURRENT"
