#!/usr/bin/env bash
# Exercise the public-API rate limit with the REAL snippets (deploy/nginx/snippets/) in a throwaway nginx
# bound to 127.0.0.1 (no TLS, no proxying, nothing installed): the DEV zone and the separate PRODUCTION
# zone. Also syntax-checks the DEV site, the PRODUCTION site (bootstrap and full phase) and the catch-all
# loaded TOGETHER, with includes pointed at the repository snippets and a throwaway self-signed
# certificate standing in for Let's Encrypt. Run on a host with nginx and openssl, e.g. the VPS or CI:
#     bash tests/e2e/nginx_ratelimit_check.sh
#
# Isolation: every nginx started or syntax-checked here uses ONLY paths under a fresh mktemp directory
# (pid, startup and runtime error logs, access log, all five temp directories). nginx run as root takes
# ownership of whatever temp directories its configuration names, so a config without them would fall back
# to the compiled-in system ones (/var/lib/nginx/*) and hand them to its default user, breaking the host's
# nginx (request bodies > 16 KB). A guard compares owner/mode of the host's nginx state directories
# (distro paths + this build's compiled-in temp/log paths) before and after the run and fails on any change.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SNIP="$ROOT/deploy/nginx/snippets"
# The DEV website's http-context file: installed in conf.d/, which nginx.conf loads before every site.
CONFD="$ROOT/deploy/nginx/conf.d/hyperchat-frontend.conf"
T="$(mktemp -d)"; PORT="${HYPERCHAT_NGINX_TEST_PORT:-18089}"; PORT_PROD=$((PORT + 1))
ngx() { nginx -e "$T/logs/startup-error.log" -p "$T" "$@"; }  # -e: even the pre-config error log stays in $T
cleanup() { ngx -c "$T/nginx.conf" -s quit 2>/dev/null || true; sleep 0.3; rm -rf "$T"; }
trap cleanup EXIT
mkdir -p "$T/logs" "$T/www" && echo ok > "$T/www/ok.txt"
# The host's nginx state directories: the distro locations plus this build's compiled-in temp/log paths
# (all five temp paths incl. http-client-body-temp-path; non-absolute values such as "stderr" are skipped).
host_dirs() {
    { printf '%s\n' /var/lib/nginx /var/log/nginx /var/cache/nginx
      nginx -V 2>&1 | grep -oE -- '--(http-[a-z-]+-temp-path|http-log-path|error-log-path)=[^ ]+' | cut -d= -f2 \
          | grep '^/' | xargs -r -n1 dirname
    } | sort -u
}
# Owner/group/mode of those directories and their direct entries (not contents or times: live traffic changes those).
host_state() { for d in $(host_dirs); do [ -e "$d" ] && find "$d" -maxdepth 1 -exec stat -c '%n %U:%G %a' {} +; done 2>/dev/null | sort; }
HOST_BEFORE="$(host_state)"
# Paths that would otherwise default to the compiled-in system locations.
ISOLATED="client_body_temp_path $T/cb; proxy_temp_path $T/px; fastcgi_temp_path $T/fc; uwsgi_temp_path $T/uw; scgi_temp_path $T/sc; access_log $T/logs/access.log;"
chmod 755 "$T" "$T/www" && chmod 644 "$T/www/ok.txt"  # nginx workers (www-data) must read the file

cat > "$T/nginx.conf" <<EOF
pid $T/nginx.pid;
error_log $T/logs/error.log warn;
events {}
http {
    $ISOLATED
    include $SNIP/hyperchat-public-limit-zone.conf;
    include $SNIP/hyperchat-prod-public-limit-zone.conf;
    server {
        listen 127.0.0.1:$PORT;
        # Serve a file (content phase, like proxy_pass in production): a "return" would run in the
        # rewrite phase, before limit_req (preaccess) ever sees the request.
        root $T/www;
        location ~ ^/api/v1/(public|metrics)/ {
            include $SNIP/hyperchat-public-limit.conf;
            try_files /ok.txt =404;
        }
        location @hyperchat_rate_limited {
            default_type application/json;
            return 429 '{"error":"Too many requests"}';
        }
        location / { try_files /ok.txt =404; }
    }
    server {  # production zone, same behaviour, own counters
        listen 127.0.0.1:$PORT_PROD;
        root $T/www;
        location ~ ^/api/v1/(public|metrics)/ {
            include $SNIP/hyperchat-prod-public-limit.conf;
            try_files /ok.txt =404;
        }
        location @hyperchat_rate_limited {
            default_type application/json;
            return 429 '{"error":"Too many requests"}';
        }
    }
}
EOF
ngx -t -q -c "$T/nginx.conf"
ngx -c "$T/nginx.conf"

# Every burst comes from 127.0.0.2, an ordinary client: 127.0.0.1 is the one peer the DEV zone exempts (the DEV
# website's server-side rendering on the same host). Linux answers the whole 127.0.0.0/8 on loopback.
CLIENT=127.0.0.2
burst() {  # $1 = path, $2 = number of back-to-back requests, $3 = port, $4... = extra curl args -> "<200> <429>"
    local ok=0 limited=0 code path="$1" n="$2" port="${3:-$PORT}"; shift 2; [ "$#" -gt 0 ] && shift
    for _ in $(seq 1 "$n"); do
        code=$(curl -s --interface "${SRC:-$CLIENT}" -o /dev/null -w '%{http_code}' "$@" "http://127.0.0.1:$port$path")
        if [ "$code" = 200 ]; then ok=$((ok + 1)); elif [ "$code" = 429 ]; then limited=$((limited + 1)); fi
    done
    echo "$ok $limited"
}

limited_body() {  # $1 = port -> the body of the first 429 among up to 10 quick requests ("none" if no 429)
    # Sampling until a 429 avoids a timing race: on a slow runner the bucket can refill one token between
    # the burst and a single follow-up request, which is then (correctly) allowed with 200.
    local out code
    for _ in $(seq 1 10); do
        out=$(curl -s --interface "$CLIENT" -w '\n%{http_code}' "http://127.0.0.1:$1/api/v1/metrics/platform")
        code=${out##*$'\n'}
        if [ "$code" = 429 ]; then echo "${out%$'\n'*}"; return; fi
    done
    echo none
}

fail=0
read -r ok limited < <(burst /api/v1/public/streamers/x 40)
echo "public: $ok x 200, $limited x 429 (40 back-to-back)"
{ [ "$ok" -ge 21 ] && [ "$ok" -le 25 ] && [ "$limited" -ge 15 ]; } || { echo "FAIL public burst"; fail=1; }
body=$(limited_body "$PORT")
echo "429 body: $body"
[ "$body" = '{"error":"Too many requests"}' ] || { echo "FAIL 429 body"; fail=1; }
read -r ok limited < <(burst /api/v1/auth/session 40)
echo "non-public: $ok x 200, $limited x 429"
[ "$limited" -eq 0 ] || { echo "FAIL non-public path limited"; fail=1; }
sleep 3
read -r ok limited < <(burst /api/v1/public/streamers/x 5)
echo "after 3s: $ok x 200, $limited x 429"
[ "$ok" -eq 5 ] || { echo "FAIL recovery"; fail=1; }
sleep 3  # refill before the exemption checks
read -r ok limited < <(SRC=127.0.0.1 burst /api/v1/public/streamers/x 40)
echo "public from the local peer 127.0.0.1: $ok x 200, $limited x 429 (40 back-to-back)"
[ "$ok" -eq 40 ] || { echo "FAIL the DEV zone must not count the local peer (the DEV website's rendering)"; fail=1; }
read -r ok limited < <(burst /api/v1/public/streamers/x 40 "$PORT" -H 'X-Forwarded-For: 127.0.0.1' -H 'X-Real-IP: 127.0.0.1')
echo "public from 127.0.0.2 claiming 127.0.0.1 in headers: $ok x 200, $limited x 429"
[ "$limited" -ge 10 ] || { echo "FAIL a forged header escaped the DEV public limit"; fail=1; }
read -r ok limited < <(SRC=127.0.0.1 burst /api/v1/public/streamers/x 40 "$PORT_PROD")
echo "production zone from 127.0.0.1: $ok x 200, $limited x 429 (no exemption in production)"
[ "$limited" -ge 10 ] || { echo "FAIL the production zone exempted the local peer"; fail=1; }
sleep 3
read -r ok limited < <(burst /api/v1/public/streamers/x 40 "$PORT_PROD")
echo "production zone: $ok x 200, $limited x 429 (40 back-to-back)"
{ [ "$ok" -ge 21 ] && [ "$ok" -le 25 ] && [ "$limited" -ge 15 ]; } || { echo "FAIL production burst"; fail=1; }
body=$(limited_body "$PORT_PROD")
[ "$body" = '{"error":"Too many requests"}' ] || { echo "FAIL production 429 body"; fail=1; }

# Syntax-check the real site files, all loaded together as on the server: includes redirected to the
# repository snippets, Let's Encrypt paths to a throwaway self-signed certificate.
mkdir -p "$T/certs"
openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj "/CN=nginx-check.invalid" \
    -keyout "$T/certs/privkey.pem" -out "$T/certs/fullchain.pem" >/dev/null 2>&1
site() { sed -e "s#/etc/nginx/snippets/#$SNIP/#g" -e "s#/etc/letsencrypt/live/[^/]*/#$T/certs/#g" "$ROOT/deploy/nginx/$1"; }
syntax() {  # $1 = label, $2... = site files loaded together
    local label="$1"; shift; : > "$T/sites.conf"
    for f in "$@"; do site "$f" >> "$T/sites.conf"; done
    cat > "$T/site-test.conf" <<EOF
pid $T/site.pid;
error_log $T/logs/site-error.log warn;
events {}
http { $ISOLATED include $CONFD; include $T/sites.conf; }
EOF
    if ngx -t -q -c "$T/site-test.conf"; then echo "syntax $label: ok"; else echo "FAIL syntax $label"; fail=1; fi
}
syntax "dev site" api.quicktestspace.site.conf
syntax "catch-all + dev (80 + 443)" 00-catchall.conf api.quicktestspace.site.conf
FRONTEND_SITES="quicktestspace.site.conf admin.quicktestspace.site.conf partners.quicktestspace.site.conf hyperchat-site-internal.conf"
# shellcheck disable=SC2086
syntax "catch-all + dev + DEV website, in installed (name) order" $(printf '%s\n' 00-catchall.conf \
    api.quicktestspace.site.conf $FRONTEND_SITES | LC_ALL=C sort)

# DEV website behaviour (deploy/README.md "DEV website on Oracle"): the real vhosts and snippets with ports, logs,
# ACME root, password file, upstreams and the marketing root pointed into this sandbox. The upstream stub echoes the
# Authorization header it received and sends the three headers nginx owns, so a leaked password or a duplicate shows.
F80=$((PORT + 6)); F443=$((PORT + 7)); FSTUB=$((PORT + 8)); FSITE=$((PORT + 9))
mkdir -p "$T/snipfe" "$T/dist/assets" "$T/www/.well-known/acme-challenge"
for f in "$SNIP"/*.conf; do sed "s#/var/log/nginx/#$T/logs/fe-#g" "$f" > "$T/snipfe/$(basename "$f")"; done
echo acme-ok > "$T/www/.well-known/acme-challenge/probe"; echo features > "$T/dist/features.html"
echo missing > "$T/dist/404.html"; echo home > "$T/dist/index.html"; echo 'x' > "$T/dist/assets/a.js"
chmod -R a+rX "$T/www" "$T/dist"
printf 'tester:%s\n' "$(openssl passwd -apr1 testpass)" > "$T/htpasswd"; chmod 644 "$T/htpasswd"
fsite() { site "$1" | sed -e "s#$SNIP/#$T/snipfe/#g" -e "s#listen 80;#listen 127.0.0.1:$F80;#" \
    -e "s#listen 443 ssl http2;#listen 127.0.0.1:$F443 ssl http2;#" -e "s#/var/log/nginx/#$T/logs/fe-#g" \
    -e "s#root /var/www/acme;#root $T/www;#" -e "s#/etc/nginx/hyperchat-dev.htpasswd#$T/htpasswd#" \
    -e "s#proxy_pass http://127.0.0.1:300[0-9];#proxy_pass http://127.0.0.1:$FSTUB;#" \
    -e "s#listen 127.0.0.1:8081;#listen 127.0.0.1:$FSITE;#" -e "s#root /opt/hyperchat-site/current/dist;#root $T/dist;#"; }
sed "s#/var/log/nginx/#$T/logs/fe-#g" "$CONFD" > "$T/fe-confd.conf"
for f in $(printf '%s\n' $FRONTEND_SITES | LC_ALL=C sort); do fsite "$f"; done > "$T/fe-sites.conf"
if grep -qE "proxy_pass http://127.0.0.1:300[0-9];|/var/log/nginx/|/etc/nginx/hyperchat-dev" "$T/fe-sites.conf"; then
    echo "FAIL DEV website: a port, log or password path was not rewritten into the sandbox"; fail=1; fi
cat > "$T/fe.conf" <<EOF
pid $T/fe.pid;
error_log $T/logs/fe-startup.log warn;
events {}
http {
    $ISOLATED
    server { listen 127.0.0.1:$FSTUB; access_log off;
             add_header X-Robots-Tag "index, follow"; add_header X-Content-Type-Options nosniff;
             add_header Strict-Transport-Security "max-age=1";
             return 200 "authorization=[\$http_authorization]\nxff=\$http_x_forwarded_for\n"; }
    include $T/fe-confd.conf;
    include $T/fe-sites.conf;
}
EOF
ngx -t -q -c "$T/fe.conf" && ngx -c "$T/fe.conf"
fe() {  # $1 = host, $2 = path, $3... = extra curl args -> headers and body
    local host="$1" path="$2"; shift 2
    curl -sk -D - --resolve "$host:$F443:127.0.0.1" "$@" "https://$host:$F443$path"
}
status() { head -n 1 | awk '{print $2}'; }
headers_once() {  # $1 = response: exactly one of each nginx-owned header, with nginx's values
    [ "$(grep -ci '^x-robots-tag: noindex, nofollow' <<<"$1")" -eq 1 ] && [ "$(grep -ci '^x-robots-tag:' <<<"$1")" -eq 1 ] \
      && [ "$(grep -ci '^x-content-type-options:' <<<"$1")" -eq 1 ] \
      && [ "$(grep -ci '^strict-transport-security: max-age=31536000' <<<"$1")" -eq 1 ] \
      && [ "$(grep -ci '^strict-transport-security:' <<<"$1")" -eq 1 ]
}
FSECRET="fetoken$$$RANDOM"
ok_fe() { echo "DEV website: $1"; }
bad_fe() { echo "FAIL DEV website: $1"; fail=1; }
for host in quicktestspace.site auth.quicktestspace.site dashboard.quicktestspace.site admin.quicktestspace.site partners.quicktestspace.site; do
    r="$(fe "$host" /x)"; [ "$(status <<<"$r")" = 401 ] && headers_once "$r" && ok_fe "$host asks for the password" \
        || bad_fe "$host without the password: $(status <<<"$r")"
done
r="$(fe auth.quicktestspace.site "/reset-password?token=$FSECRET" -u tester:testpass)"
{ [ "$(status <<<"$r")" = 200 ] && grep -q '^authorization=\[\]$' <<<"$r" && headers_once "$r"; } \
    && ok_fe "with the password: 200, the app sees no Authorization header, one copy of each nginx header" \
    || bad_fe "password run: $r"
r="$(fe overlay.quicktestspace.site "/?token=$FSECRET")"
[ "$(status <<<"$r")" = 200 ] && headers_once "$r" && ok_fe "overlay needs no password (OBS)" || bad_fe "overlay: $(status <<<"$r")"
for spec in "quicktestspace.site /api/revalidate" "quicktestspace.site /API/Revalidate/" "overlay.quicktestspace.site /api/revalidate"; do
    read -r host path <<<"$spec"
    [ "$(fe "$host" "$path" -u tester:testpass -X POST | status)" = 404 ] && ok_fe "$host$path is 404 from outside" \
        || bad_fe "$host$path reachable from outside"
done
r="$(fe quicktestspace.site /robots.txt)"
[ "$(status <<<"$r")" = 200 ] && grep -q '^Disallow: /$' <<<"$r" && ok_fe "robots.txt disallows, without the password" \
    || bad_fe "robots.txt: $r"
r="$(fe www.quicktestspace.site '/a?b=1')"
[ "$(status <<<"$r")" = 308 ] && grep -qi '^location: https://quicktestspace.site/a?b=1' <<<"$r" \
    && ok_fe "www: 308 to the apex before any password" || bad_fe "www: $r"
r="$(curl -s -D - -H 'Host: quicktestspace.site' "http://127.0.0.1:$F80/.well-known/acme-challenge/probe")"
[ "$(status <<<"$r")" = 200 ] && grep -q '^acme-ok$' <<<"$r" && ok_fe "ACME challenge open on port 80" || bad_fe "ACME: $r"
[ "$(curl -s -o /dev/null -w '%{http_code}' -H 'Host: admin.quicktestspace.site' "http://127.0.0.1:$F80/x?token=$FSECRET")" = 301 ] \
    && ok_fe "port 80 otherwise redirects to HTTPS" || bad_fe "port 80 redirect"
site_get() { curl -s -D - "http://127.0.0.1:$FSITE$1"; }
r="$(site_get /)"; [ "$(status <<<"$r")" = 200 ] && grep -q '^home$' <<<"$r" \
    && ok_fe "marketing: home page /" || bad_fe "marketing /: $r"
r="$(site_get /features)"; [ "$(status <<<"$r")" = 200 ] && grep -q '^features$' <<<"$r" \
    && ok_fe "marketing: clean URL /features" || bad_fe "marketing /features: $r"
r="$(site_get /about)"; [ "$(status <<<"$r")" = 308 ] && grep -qi '^location: /company' <<<"$r" \
    && ok_fe "marketing: /about 308 to /company (relative)" || bad_fe "marketing /about: $r"
r="$(site_get /nope)"; [ "$(status <<<"$r")" = 404 ] && grep -q '^missing$' <<<"$r" \
    && ok_fe "marketing: unknown path 404 with the site's 404 page" || bad_fe "marketing 404: $r"
site_get /assets/a.js | grep -qi '^cache-control: public, max-age=31536000, immutable' \
    && ok_fe "marketing: /assets/ immutable" || bad_fe "marketing /assets/ cache"
# the page limit (burst 80): nginx's own 429 must not be stored, and a page that was served keeps the app's own rule
r="$(curl -sk -D - -o /dev/null --resolve "overlay.quicktestspace.site:$F443:127.0.0.1" "https://overlay.quicktestspace.site:$F443/?n=[1-200]" | tr -d '\r')"
refused="$(grep -c '^HTTP/[0-9.]* 429' <<<"$r" || true)"; served="$(grep -c '^HTTP/[0-9.]* 200' <<<"$r" || true)"
[ "$refused" -ge 20 ] && [ "$served" -ge 60 ] && [ "$(grep -ci '^cache-control: no-store$' <<<"$r" || true)" -eq "$refused" ] \
    && ok_fe "every 429 ($refused) is no-store, the $served served pages are left alone" || bad_fe "429 caching: $refused refused, $served served"
ngx -c "$T/fe.conf" -s quit 2>/dev/null || true; sleep 0.3
if grep -rq "$FSECRET" "$T"/logs/fe-*; then bad_fe "a query-string token reached a log"
else ok_fe "no query-string token in any log"; fi
grep -q 'GET /reset-password HTTP' "$T/logs/fe-access.log" && ok_fe "the access log still records the path" \
    || bad_fe "control: the access log did not record the request"

# Cloudflare (LB-7, docs/operations/cloudflare-country-validation.md): the real API vhosts, as shipped (include
# commented out) and with the include turned on. 127.0.0.3 stands in for a Cloudflare edge (added to the sandbox copy's
# trusted ranges), 127.0.0.2 for any other client. The stub answers with the X-Forwarded-For nginx sent: its last hop
# must always be the TCP peer, because that is the one address app.core.proxy believes.
CF443=$((PORT + 10)); CFSTUB=$((PORT + 11)); CF80=$((PORT + 12)); VIEWER=203.0.113.9; OTHER=198.51.100.7
mkdir -p "$T/cf"
for ca in ours other; do
    openssl req -x509 -nodes -newkey rsa:2048 -days 1 -subj "/CN=$ca-ca.invalid" -keyout "$T/cf/$ca-ca.key" \
        -out "$T/cf/$ca-ca.pem" >/dev/null 2>&1
    openssl req -nodes -newkey rsa:2048 -subj "/CN=$ca-client.invalid" -keyout "$T/cf/$ca.key" -out "$T/cf/$ca.csr" >/dev/null 2>&1
    openssl x509 -req -days 1 -in "$T/cf/$ca.csr" -CA "$T/cf/$ca-ca.pem" -CAkey "$T/cf/$ca-ca.key" -CAcreateserial \
        -out "$T/cf/$ca.pem" >/dev/null 2>&1
done
{ sed "s#/etc/nginx/cloudflare/hyperchat-aop-ca.pem#$T/cf/ours-ca.pem#" "$SNIP/hyperchat-cloudflare-origin.conf"
  echo "set_real_ip_from 127.0.0.3;"; } > "$T/cf/origin.conf"
cfsite() { site "$1" | sed -e "s#listen 80;#listen 127.0.0.1:$CF80;#" \
    -e "s#listen 443 ssl\( http2\)\{0,1\};#listen 127.0.0.1:$CF443 ssl\1;#" \
    -e "s#/var/log/nginx/#$T/logs/cf-#g" -e "s#root /var/www/acme;#root $T/www;#" \
    -e "s#proxy_pass http://unix:/run/hyperchat-\(prod-\)\{0,1\}api\.sock:;#proxy_pass http://127.0.0.1:$CFSTUB;#"; }
cf_start() {  # $1 = site file, $2 = shipped | on
    cfsite "$1" > "$T/cf/site.conf"
    if [ "$2" = on ]; then
        sed -i "s|^    # include .*/hyperchat-cloudflare-origin.conf;|    include $T/cf/origin.conf;|" "$T/cf/site.conf"
        grep -q "^    include $T/cf/origin.conf;" "$T/cf/site.conf" || { echo "FAIL $1: no Cloudflare include to turn on"; fail=1; }
    fi
    cat > "$T/cf.conf" <<EOF
pid $T/cf.pid;
error_log $T/logs/cf-startup.log warn;
events {}
http {
    $ISOLATED
    server { listen 127.0.0.1:$CFSTUB; access_log off; return 200 "xff=\$http_x_forwarded_for\n"; }
    include $T/cf/site.conf;
}
EOF
    ngx -t -q -c "$T/cf.conf" && ngx -c "$T/cf.conf"; sleep 0.3
}
cf() {  # $1 = label, $2 = expected "<status> <X-Forwarded-For the app gets>", $3 = source address, $4... = curl args
    local label="$1" want="$2" src="$3" out got; shift 3
    out="$(curl -sk --interface "$src" --resolve "$CFHOST:$CF443:127.0.0.1" -H "CF-Connecting-IP: $VIEWER" \
        -H 'CF-IPCountry: US' -H "X-Forwarded-For: $OTHER" -w 'status=%{http_code}' "$@" \
        "https://$CFHOST:$CF443/api/v1/auth/session")"
    got="${out##*status=} $(sed -n 's/^xff=//p' <<<"$out")"
    if [ "${got% }" = "$want" ]; then echo "cloudflare $CFHOST $label: ok"
    else echo "FAIL cloudflare $CFHOST $label: got [$got], want [$want]"; fail=1; fi
}
OURS=(--cert "$T/cf/ours.pem" --key "$T/cf/ours.key"); OTHERS=(--cert "$T/cf/other.pem" --key "$T/cf/other.key")
CF_SITES="api.quicktestspace.site"; [ "${HYPERCHAT_NGINX_DEV_ONLY:-}" = 1 ] || CF_SITES="$CF_SITES api.hyperchat.space"
for CFHOST in $CF_SITES; do
    cf_start "$CFHOST.conf" shipped
    cf "as shipped, any client: forged headers change nothing" "200 $OTHER, 127.0.0.2, 127.0.0.2" 127.0.0.2
    cf "as shipped, an edge address is not rewritten" "200 $OTHER, 127.0.0.3, 127.0.0.3" 127.0.0.3
    ngx -c "$T/cf.conf" -s quit 2>/dev/null || true; sleep 0.3
    cf_start "$CFHOST.conf" on
    cf "on, our zone: the viewer, then the edge as last hop" "200 $OTHER, $VIEWER, 127.0.0.3" 127.0.0.3 "${OURS[@]}"
    cf "on, an edge address without a certificate" 403 127.0.0.3
    cf "on, an edge address with another zone's certificate" 400 127.0.0.3 "${OTHERS[@]}"
    cf "on, straight to the origin" 403 127.0.0.2
    cf "on, our certificate from outside Cloudflare: not rewritten" "200 $OTHER, 127.0.0.2, 127.0.0.2" 127.0.0.2 "${OURS[@]}"
    cf "on, this host's own rendering needs no certificate" "200 $OTHER, 127.0.0.1, 127.0.0.1" 127.0.0.1
    ngx -c "$T/cf.conf" -s quit 2>/dev/null || true; sleep 0.3
    grep -q "^$VIEWER " "$T/logs/cf-access.log" || { echo "FAIL $CFHOST: the access log does not show the viewer"; fail=1; }
    rm -f "$T"/logs/cf-*
done

# The website hosts with their one Cloudflare include turned on (hyperchat-frontend-server.conf).
sed -i "s|^# include .*/hyperchat-cloudflare-origin.conf;|include $T/cf/origin.conf;|" "$T/snipfe/hyperchat-frontend-server.conf"
grep -q "^include $T/cf/origin.conf;" "$T/snipfe/hyperchat-frontend-server.conf" || bad_fe "no Cloudflare include to turn on"
ngx -t -q -c "$T/fe.conf" && ngx -c "$T/fe.conf"; sleep 0.3
fe_cf() {  # $1 = host, $2 = source address, $3 = the visitor, $4... = curl args -> response
    local host="$1" src="$2" visitor="$3"; shift 3
    fe "$host" /x --interface "$src" -u tester:testpass -H "CF-Connecting-IP: $visitor" "$@"
}
for host in quicktestspace.site www.quicktestspace.site auth.quicktestspace.site dashboard.quicktestspace.site \
        overlay.quicktestspace.site admin.quicktestspace.site partners.quicktestspace.site; do
    r="$(fe_cf "$host" 127.0.0.3 "$VIEWER" "${OURS[@]}")"
    if [ "$host" = www.quicktestspace.site ]; then [ "$(status <<<"$r")" = 308 ]
    else [ "$(status <<<"$r")" = 200 ] && grep -q "^xff=$VIEWER$" <<<"$r"; fi \
        && ok_fe "Cloudflare on, $host: served through our zone, for the visitor's address" || bad_fe "Cloudflare on, $host: $r"
    got="$(fe_cf "$host" 127.0.0.3 "$VIEWER" | status) $(fe_cf "$host" 127.0.0.3 "$VIEWER" "${OTHERS[@]}" | status)"
    got="$got $(fe_cf "$host" 127.0.0.2 "$VIEWER" | status)"
    [ "$got" = "403 400 403" ] && ok_fe "Cloudflare on, $host: refused without our certificate" \
        || bad_fe "Cloudflare on, $host: no certificate, another one, straight to the origin: got $got, want 403 400 403"
done
used="$(curl -sk -o /dev/null -w '%{http_code}\n' --interface 127.0.0.3 "${OURS[@]}" -H "CF-Connecting-IP: $VIEWER" \
    --resolve "overlay.quicktestspace.site:$F443:127.0.0.1" "https://overlay.quicktestspace.site:$F443/?n=[1-200]")"
r="$(fe_cf overlay.quicktestspace.site 127.0.0.3 "$OTHER" "${OURS[@]}" | status)"
grep -q '^429$' <<<"$used" && [ "$r" = 200 ] && ok_fe "Cloudflare on: one visitor's page limit does not touch another visitor" \
    || bad_fe "Cloudflare on: the second visitor got $r, the first $(sort <<<"$used" | uniq -c | xargs)"
ngx -c "$T/fe.conf" -s quit 2>/dev/null || true; sleep 0.3

# HYPERCHAT_NGINX_DEV_ONLY=1: DEV's own host (Ubuntu 24.04, nginx 1.24) has no production file, and 1.24 lacks the
# production vhost's "http2 on;": only the rate-limit zones and the DEV/catch-all syntax above run there.
if [ "${HYPERCHAT_NGINX_DEV_ONLY:-}" != 1 ]; then
syntax "catch-all + dev + production bootstrap (port 80)" 00-catchall.conf api.quicktestspace.site.conf api.hyperchat.space.acme.conf
syntax "catch-all + dev + production (80 + 443)" 00-catchall.conf api.quicktestspace.site.conf api.hyperchat.space.conf

# Access logs (security audit F1): run the REAL DEV and production site files, with their listen ports, log file,
# ACME root and upstream pointed into this sandbox (the upstream is a stub that answers 200), send requests that
# carry a secret marker in the query string and in the Referer, and require that the marker never reaches the
# log. Production must drop every query string and referrer; DEV drops them under /api/v1/obs/, /api/v1/admin/ and
# /api/v1/realtime/. A control proves the log would show a query string if one were written.
P80=$((PORT + 2)); P443=$((PORT + 3)); STUB=$((PORT + 4))
SECRET="obs_logcanary$$$RANDOM"; CONTROL="visiblecontrol$$$RANDOM"
logsite() { site "$1" | sed -e "s#listen 80;#listen 127.0.0.1:$P80;#" -e "s#listen 443 ssl\( http2\)\{0,1\};#listen 127.0.0.1:$P443 ssl\1;#" \
    -e "s#/var/log/nginx/access.log#$T/logs/site-access.log#g" -e "s#/var/log/nginx/error.log#$T/logs/site-error.log#g" \
    -e "s#root /var/www/acme;#root $T/www;#" \
    -e "s#proxy_pass http://unix:/run/hyperchat-\(prod-\)\{0,1\}api\.sock:;#proxy_pass http://127.0.0.1:${UPSTREAM:-$STUB};#"
}  # the API sockets (NV5-2) become the sandbox's TCP stub; the check below proves every proxy_pass was rewritten
logsite_checked() { local out; out="$(logsite "$1")"
  if printf '%s\n' "$out" | grep -q "proxy_pass http://unix:"; then echo "FAIL $1: a proxy_pass was not rewritten" >&2; return 1; fi
  printf '%s\n' "$out"; }
{ logsite_checked api.quicktestspace.site.conf && logsite_checked api.hyperchat.space.conf; } > "$T/logtest-sites.conf" || exit 1
cat > "$T/logtest.conf" <<EOF
pid $T/logtest.pid;
error_log $T/logs/logtest-error.log warn;
events {}
http {
    $ISOLATED
    server { listen 127.0.0.1:$STUB; access_log off; return 200 "stub\n"; }
    include $T/logtest-sites.conf;
}
EOF
ngx -t -q -c "$T/logtest.conf" && ngx -c "$T/logtest.conf"
tls() {  # $1 = host, $2 = path and query
    curl -sk -o /dev/null -w '%{http_code}' -H "Referer: https://evil.invalid/?token=$SECRET" \
        --resolve "$1:$P443:127.0.0.1" "https://$1:$P443$2"
}
codes=""
for path in "/api/v1/obs/audio/next?token=$SECRET" "/api/v1/realtime/pusher/auth?token=$SECRET" \
            "/api/v1/public/streamers/x?token=$SECRET" "/api/v1/auth/session?reset=$SECRET"; do
    codes="$codes $(tls api.hyperchat.space "$path")"
done
codes="$codes $(curl -s -o /dev/null -w '%{http_code}' -H 'Host: api.hyperchat.space' \
    "http://127.0.0.1:$P80/api/v1/obs/audio/next?token=$SECRET")"  # port 80: the redirect to HTTPS
for path in "/api/v1/obs/audio/next?token=$SECRET" "/api/v1/realtime/pusher/auth?token=$SECRET" \
            "/api/v1/admin/users?q=$SECRET"; do  # admin searches carry personal data (an email) in the query
    codes="$codes $(tls api.quicktestspace.site "$path")"
done
codes="$codes $(curl -s -o /dev/null -w '%{http_code}' -H 'Host: api.quicktestspace.site' \
    "http://127.0.0.1:$P80/api/v1/obs/audio/next?token=$SECRET")"  # DEV port 80: the redirect (F1-R)
codes="$codes $(curl -sk -o /dev/null -w '%{http_code}' --resolve "api.quicktestspace.site:$P443:127.0.0.1" \
    "https://api.quicktestspace.site:$P443/api/v1/auth/session?control=$CONTROL")"  # DEV logs other queries in full
ngx -c "$T/logtest.conf" -s quit 2>/dev/null || true; sleep 0.3
echo "access-log requests:$codes"
[ "$codes" = " 200 200 200 200 301 200 200 200 301 200" ] || { echo "FAIL access-log requests did not reach the sites"; fail=1; }
lines=$(grep -c . "$T/logs/site-access.log" || true)
echo "access-log lines written: $lines"
[ "$lines" -eq 10 ] || { echo "FAIL access log should have 10 lines"; fail=1; }
if grep -q "$SECRET" "$T/logs/site-access.log"; then
    echo "FAIL a query string or referrer secret reached the access log:"; grep -n "$SECRET" "$T/logs/site-access.log" | sed "s/$SECRET/<secret>/g"; fail=1
else echo "access log: no query-string or referrer secret (production: every request; DEV: /obs/, /realtime/, /admin/)"; fi
grep -q "$CONTROL" "$T/logs/site-access.log" || { echo "FAIL control: the DEV query string was not logged, so this check proves nothing"; fail=1; }
[ "$(grep -c 'GET /api/v1/obs/audio/next HTTP' "$T/logs/site-access.log" || true)" -eq 4 ] \
    || { echo "FAIL the redacted lines should still show the path"; fail=1; }

# Error logs (F1-R): with the upstream down, nginx writes an error-log line holding the full request line. The
# token paths (production and DEV) must not; other production paths keep that diagnostic (a control proves the check would
# see a query string there), and the access log still records each failure with its upstream status.
DOWN=$((PORT + 5))  # nothing listens here: connection refused
rm -f "$T"/logs/site-*.log
{ UPSTREAM=$DOWN logsite_checked api.quicktestspace.site.conf && UPSTREAM=$DOWN logsite_checked api.hyperchat.space.conf; } > "$T/logtest-sites.conf" || exit 1
sed -i "s#error_log $T/logs/logtest-error.log warn;#error_log $T/logs/site-error.log warn;#" "$T/logtest.conf"
ngx -t -q -c "$T/logtest.conf" && ngx -c "$T/logtest.conf"
CONTROL2="errorcontrol$$$RANDOM"
codes="$(tls api.hyperchat.space "/api/v1/obs/audio/next?token=$SECRET") $(tls api.hyperchat.space "/api/v1/realtime/pusher/auth?token=$SECRET")"
codes="$codes $(tls api.quicktestspace.site "/api/v1/obs/audio/next?token=$SECRET")"  # DEV: the same location
codes="$codes $(curl -sk -o /dev/null -w '%{http_code}' --resolve "api.hyperchat.space:$P443:127.0.0.1" \
    "https://api.hyperchat.space:$P443/api/v1/auth/session?probe=$CONTROL2")"
ngx -c "$T/logtest.conf" -s quit 2>/dev/null || true; sleep 0.3
echo "upstream-down requests: $codes"
[ "$codes" = "502 502 502 502" ] || { echo "FAIL upstream-down requests should all be 502"; fail=1; }
if grep -rq "$SECRET" "$T/logs/"; then
    echo "FAIL an OBS token reached a log with the upstream down:"; grep -rn "$SECRET" "$T/logs/" | sed "s/$SECRET/<secret>/g"; fail=1
else echo "error log: no OBS token from the token paths, production and DEV (upstream down)"; fi
grep -q "$CONTROL2" "$T/logs/site-error.log" \
    || { echo "FAIL control: the error log did not record the failing request elsewhere, so this check proves nothing"; fail=1; }
[ "$(grep -c '" 502 .* us=502 rt=' "$T/logs/site-access.log" || true)" -eq 3 ] \
    || { echo "FAIL the access log should record the 3 failures with their upstream status"; fail=1; }

# Webhook rate limit (T22): the REAL DEV and production site files (upstream = the 200 stub) limit every provider
# webhook route per IP: 10 r/s, burst 50, then a JSON 429. One keep-alive curl sends each burst, so the bucket
# barely refills during it. Both sites share one bucket for all five routes, each site its own zone, and a
# non-webhook path stays unlimited (control).
{ logsite_checked api.quicktestspace.site.conf && logsite_checked api.hyperchat.space.conf; } > "$T/logtest-sites.conf" || exit 1
ngx -t -q -c "$T/logtest.conf" && ngx -c "$T/logtest.conf"
WEBHOOKS="razorpay stripe didit telegram discord"
wh() {  # $1 = host, $2... = "<count>:<path>" -> per request "<body>" then "<status> <path>", one keep-alive connection
    local host="$1" urls=() spec i; shift
    for spec in "$@"; do for i in $(seq 1 "${spec%%:*}"); do urls+=("https://$host:$P443${spec#*:}"); done; done
    curl -sk --resolve "$host:$P443:127.0.0.1" -X POST -H 'Content-Type: application/json' -d '{}' \
        -w '\n%{http_code} %{url_effective}\n' "${urls[@]}" | sed "s#https://$host:$P443##"
}
codes() { grep -E '^[0-9]{3} /' || true; }  # the status lines of wh's output
count() { grep -c "$1" || true; }
for host in api.hyperchat.space api.quicktestspace.site; do
    # 80 to one route, then 2 to each route: the bucket is empty by then, so every route must answer 429.
    raw="$(wh "$host" 80:/api/v1/webhooks/razorpay $(for w in $WEBHOOKS; do echo "2:/api/v1/webhooks/$w"; done))"
    out="$(codes <<<"$raw")"
    ok=$(head -n 80 <<<"$out" | count '^200 '); limited=$(head -n 80 <<<"$out" | count '^429 ')
    echo "$host webhooks: $ok x 200, $limited x 429 (80 back-to-back)"
    { [ "$ok" -ge 51 ] && [ "$ok" -le 56 ] && [ "$limited" -ge 24 ]; } || { echo "FAIL $host webhook burst"; fail=1; }
    for w in $WEBHOOKS; do
        [ "$(tail -n 10 <<<"$out" | count "^429 /api/v1/webhooks/$w\$")" -eq 2 ] \
            || { echo "FAIL $host /api/v1/webhooks/$w not limited"; fail=1; }
    done
    all429=$(count '^429 ' <<<"$out")  # every 429 carries the JSON body of @hyperchat_rate_limited
    [ "$all429" -ge 34 ] && [ "$(count '^{"error":"Too many requests"}$' <<<"$raw")" -eq "$all429" ] \
        || { echo "FAIL $host webhook 429 bodies"; fail=1; }
    out="$(wh "$host" 10:/api/v1/auth/session | codes)"
    [ "$(count '^429 ' <<<"$out")" -eq 0 ] && [ "$(count '^200 ' <<<"$out")" -eq 10 ] \
        || { echo "FAIL $host: a non-webhook path was limited by the webhook zone"; fail=1; }
done
echo "webhook limit: all five routes limited on both sites, own zone per site, other paths untouched"
ngx -c "$T/logtest.conf" -s quit 2>/dev/null || true; sleep 0.3

# P-12: the limits of "location /" (real DEV and production files). The sandbox alone believes X-Test-IP, so that one
# curl can be any client. Each request list is one keep-alive connection; the buckets refill a little while it runs.
COOKIE="Cookie: __Host-hc_session=x"
app() {  # $1 = host, stdin = "<count> <method> <client> <path> [extra header]" -> one status per request
    local n method client path extra i
    while read -r n method client path extra; do for ((i = 0; i < n; i++)); do
        printf 'url = "https://%s:%s%s"\nrequest = "%s"\nheader = "X-Test-IP: %s"\n' "$1" "$P443" "$path" "$method" "${client//%/$i}"
        printf 'header = "X-Forwarded-For: 198.51.100.%s"\nheader = "CF-Connecting-IP: 198.51.100.%s"\n' "$((i % 250))" "$((i % 250))"
        [ -z "$extra" ] || printf 'header = "%s"\n' "$extra"
        printf 'resolve = "%s:%s:127.0.0.1"\ninsecure\nsilent\noutput = "/dev/null"\nwrite-out = "%%{http_code}\\n"\nnext\n' "$1" "$P443"
    done; done | sed '$d' | curl -K -
}
passed() { grep -c '^200$' || true; }
within() {  # $1 = what, $2 = number, $3 = least, $4 = most
    if [ "$2" -ge "$3" ] && [ "$2" -le "$4" ]; then echo "$SITE $1: $2 passed"
    else echo "FAIL $SITE $1: $2 passed, expected $3 to $4"; fail=1; fi
}
app_start() {  # a fresh nginx: empty buckets
    rm -f "$T"/logs/site-access.log; ngx -t -q -c "$T/apptest.conf" && ngx -c "$T/apptest.conf"; sleep 0.3
}
app_stop() { ngx -c "$T/apptest.conf" -s quit 2>/dev/null || true; sleep 0.4; }
sed -e "s#^http {#http { set_real_ip_from 127.0.0.0/8; real_ip_header X-Test-IP;#" "$T/logtest.conf" > "$T/apptest.conf"
P=/api/v1/auth/session
for order in shipped reversed; do
  if [ "$order" = reversed ]; then  # the result must not depend on the order of the limit lines
    mkdir -p "$T/snip-rev"; cp "$SNIP"/*.conf "$T/snip-rev/"
    for f in app-limit prod-app-limit; do tac "$SNIP/hyperchat-$f.conf" > "$T/snip-rev/hyperchat-$f.conf"; done
    sed -i "s#$SNIP/#$T/snip-rev/#g" "$T/logtest-sites.conf"
  fi
  for SITE in api.hyperchat.space api.quicktestspace.site; do
    app_start
    within "$order: one address carrying a session cookie, 300 at once" "$(app "$SITE" <<<"300 GET 203.0.113.1 $P $COOKIE" | passed)" 201 260
    within "$order: one address without a session cookie, 150 at once, invented address headers" "$(app "$SITE" <<<"150 GET 203.0.113.2 $P" | passed)" 101 125
    # 800 more refused requests of that address: were they counted for everybody, the next address would get nothing
    app "$SITE" <<<"800 GET 203.0.113.2 $P" >/dev/null
    within "$order: another address after 800 refused requests of the first" "$(app "$SITE" <<<"90 GET 203.0.113.3 $P" | passed)" 90 90
    app_stop; app_start
    within "$order: 150 addresses of one IPv6 /64" "$(app "$SITE" <<<"150 GET 2001:db8:77:1::% $P" | passed)" 101 125
    within "$order: another /64 of it" "$(app "$SITE" <<<"20 GET 2001:db8:77:2::% $P" | passed)" 20 20
    within "$order: everyone without a session cookie, 500 addresses" "$(app "$SITE" <<<"500 GET 2001:db8:%:1::1 $P" | passed)" 80 290
    out="$(app "$SITE" <<<"400 GET 2001:db8:%:2::1 $P
50 OPTIONS 203.0.113.8 /api/v1/dashboard/settings
100 GET 203.0.113.9 $P $COOKIE")"
    within "$order: permission requests and session cookies while strangers are over their total" "$(tail -n 150 <<<"$out" | passed)" 150 150
    app_stop
  done
done
sed -i "s#$T/snip-rev/#$SNIP/#g" "$T/logtest-sites.conf"
for SITE in api.hyperchat.space api.quicktestspace.site; do
    app_start
    within "everyone carrying a session cookie, 2,000 addresses" "$(app "$SITE" <<<"2000 GET 2001:db8:%:3::1 $P $COOKIE" | passed)" 601 1999
    app_stop; app_start
    within "player files, 400 at once" "$(app "$SITE" <<<"400 GET 203.0.113.4 /obs/media.html" | passed)" 400 400
    app "$SITE" <<<"900 GET 203.0.113.5 $P?probe=$SECRET" >/dev/null
    logged="$(grep -c '^203.0.113.5 .* 429 ' "$T/logs/site-access.log" || true)"
    within "refused requests in the access log (1 in 1,000 of about 790)" "$logged" 0 8
    if grep -q "limiting requests" "$T"/logs/site-error.log "$T"/logs/logtest-error.log 2>/dev/null; then
        echo "FAIL $SITE: a refused request wrote an error-log line"; fail=1; fi
    # what a browser may read of nginx's own 429
    dom="${SITE#api.}"
    seen() {  # $1 = path, $2 = origin -> "<allowed origin or -> <credentials or ->" of a 429
        local r
        for _ in $(seq 1 300); do
            r="$(curl -sk -D - --resolve "$SITE:$P443:127.0.0.1" -H 'X-Test-IP: 203.0.113.5' -H "Origin: $2" "https://$SITE:$P443$1")"
            [ "$(status <<<"$r")" = 429 ] && break
        done
        r="$(tr -d '\r' <<<"$r")"
        for h in '^retry-after: 1$' '^cache-control: no-store$' '^vary: origin$' '^access-control-expose-headers: retry-after$' '^x-content-type-options: nosniff$' \
                 '^referrer-policy: no-referrer$' '^strict-transport-security: max-age=31536000$' '^content-type: application/json$'; do
            [ "$(grep -ci "$h" <<<"$r")" -eq 1 ] || { echo "missing $h"; return; }; done
        echo "$(sed -n 's/^access-control-allow-origin: //Ip' <<<"$r" | grep . || echo -)" \
             "$(sed -n 's/^access-control-allow-credentials: //Ip' <<<"$r" | grep . || echo -)"
    }
    while read -r path origin want; do
        got="$(seen "$path" "$origin")"
        [ "$got" = "$want" ] || { echo "FAIL $SITE 429 for $origin on $path: got [$got], want [$want]"; fail=1; }
    done <<EOF
$P https://dashboard.$dom https://dashboard.$dom true
$P https://admin.$dom https://admin.$dom true
$P https://$dom https://$dom -
$P https://overlay.$dom https://overlay.$dom -
/api/v1/admin/users https://admin.$dom https://admin.$dom true
/api/v1/admin/users https://dashboard.$dom - -
/api/v1/agency/session https://dashboard.$dom - -
$P https://$dom.example - -
$P http://$dom - -
$P https://$dom:8443 - -
$P null - -
EOF
    [ "$(seen /api/v1/agency/session "https://partners.$dom")" = "https://partners.$dom true" ] \
        || { echo "FAIL $SITE: the partner portal cannot read its 429"; fail=1; }
    app_stop
done
echo "request limits (P-12): checked on both sites"
else echo "DEV-only mode: production syntax, access/error-log and webhook-limit checks not run (they load the production vhost)"; fi

ngx -c "$T/nginx.conf" -s quit 2>/dev/null || true; sleep 0.3
if [ "$(host_state)" = "$HOST_BEFORE" ]; then echo "host nginx state ($(host_dirs | tr '\n' ' ')): unchanged"
else echo "FAIL host nginx state changed:"; diff <(echo "$HOST_BEFORE") <(host_state) || true; fail=1; fi

[ "$fail" -eq 0 ] && echo "nginx rate-limit check: PASS" || { echo "nginx rate-limit check: FAIL"; exit 1; }
