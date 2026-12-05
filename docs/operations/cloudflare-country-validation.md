# Cloudflare country: the V-CF validation runbook (register P-3, workstream W2)

Design of record: the Stripe and ledger decision register of 2026-12-05 (P-3, Section 5 V-CF, Section 6 W2).
**Nothing here is done yet, and nothing in this file authorizes doing it.** DNS, Cloudflare, nginx on any host,
firewalls and the setting below each need the owner's separate go. This file is the checklist for that day.

## What the code does today

- `HYPERCHAT_CLOUDFLARE_TRUST_ENABLED` (default **false**). Off: the client address is decided exactly as before
  (`app.core.proxy`: the right-most `X-Forwarded-For` hop nginx appended), and the donor country is unknown, so
  checkout offers Razorpay only. Startup refuses it together with `HYPERCHAT_PAYMENT_STATIC_COUNTRY`.
- On, and only for a request that came through nginx's Unix socket whose **nginx-appended hop is a Cloudflare edge
  address** (`app.core.proxy.CLOUDFLARE_RANGES`, Cloudflare's published lists, fetched 2026-12-05):
  - the client address becomes `CF-Connecting-IP` (exactly one value, a valid address; otherwise unknown), so every
    per-IP limit keeps counting per viewer, HTTP and WebSocket alike;
  - `CF-IPCountry` (exactly one value, two upper-case letters, not `XX`, not `T1`) becomes the trusted country
    (`app.payments.stripe.CloudflareCountry`). A viewer address inside Cloudflare's own ranges (a Worker, another
    zone's subrequest) gives no country.
- Any other request (straight to the origin, a TCP peer, a local socket call, a hop outside the ranges) ignores both
  headers: same address as before, country unknown.
- **Range membership is not proof the request came through our zone.** Any Cloudflare customer can send requests
  from these ranges and point them at our origin. The gate may be turned on only after step (1) below.
- Stripe stays unreachable whatever the country says until its own gates pass (OD-G1, G1, G6): this reader only
  supplies the country `app.payments.stripe.gateways()` routes on.
- The card-country risk signal (P-2) is stored and compared in W1's attempt schema; this reader only gives the IP
  country.

## V-CF steps

Run on DEV first (`api.quicktestspace.site`), then production. Record evidence for each step; a failed step stops.

### (1) Origin lockdown: the API is reachable only through our Cloudflare zone

Supported path: **zone-level Authenticated Origin Pulls with our own certificate** (not Cloudflare's shared one,
which every Cloudflare customer can present), plus the origin firewall.

- Generate our own client certificate for the zone; upload it to Cloudflare (zone-level AOP) and enable AOP.
- nginx, in the API `server { listen 443 ... }` block (example, not installed anywhere):

  ```nginx
  ssl_client_certificate /etc/nginx/cloudflare/hyperchat-aop-ca.pem;  # the CA of OUR zone certificate only
  ssl_verify_client on;
  ```

- Origin firewall: allow 80/443 only from Cloudflare's ranges (the same lists as `CLOUDFLARE_RANGES`), keep SSH as
  it is today. Mind the ACME HTTP-01 path on port 80 (certificate renewal) before restricting 80.
- Evidence: from a non-Cloudflare host, `curl -sv https://<origin IP>/nginx-health -H 'Host: <api host>'` fails (TCP
  refused or TLS handshake refused); through Cloudflare the same path answers `ok`.

A Cloudflare Tunnel is the register's alternative, but its hop is loopback (`cloudflared` on the host), which this
code never treats as Cloudflare. Choosing a Tunnel needs a dedicated nginx listener and a small app change first.

### (2) `CF-IPCountry` trusted only on that path

- Unit evidence: `backend/tests/test_cloudflare_country.py` (gate off, spoofed headers from outside Cloudflare, a
  TCP peer, `XX` / `T1` / malformed / duplicate values) and `test_a_spoofed_cloudflare_country_never_opens_stripe` in
  `backend/tests/payments/test_stripe_db.py`.
- Live evidence after (1): a request straight to the origin with `CF-IPCountry: US` cannot connect at all; one through
  Cloudflare carries the edge's own value (Cloudflare overwrites a client-sent `CF-IPCountry` and
  `CF-Connecting-IP`).

### (3) nginx restores the real client address from Cloudflare's ranges

nginx's own per-IP zones (`hyperchat_public`, the webhook zone) key on `$binary_remote_addr`, so nginx must restore
the viewer itself, **and** the app must still see the edge as the right-most hop to know the request came through
Cloudflare. Example for the API `server` block (not installed anywhere; one `set_real_ip_from` per range):

```nginx
set_real_ip_from 173.245.48.0/20;   # ... every range of https://www.cloudflare.com/ips-v4/ and /ips-v6/
real_ip_header CF-Connecting-IP;
real_ip_recursive off;
```

and in **every** location that proxies to the socket, replace the `X-Forwarded-For` line with:

```nginx
proxy_set_header X-Forwarded-For "$proxy_add_x_forwarded_for, $realip_remote_addr";
```

`$realip_remote_addr` is the TCP peer before the rewrite (the edge on the Cloudflare path, the client otherwise), so
the right-most hop stays the address nginx itself saw, exactly as today. Without that change the right-most hop is
the restored viewer, the app sees no Cloudflare edge, and the country stays unknown (safe, but Stripe never routes).

- Before installing: re-fetch both lists and compare with `CLOUDFLARE_RANGES` (update the constant in a PR if they
  differ); `backend/tests/test_health_proxy_chain.py` pins the current `X-Forwarded-For` line and must be updated
  in the same PR; the deployment-config CI job (`nginx -t` in a throwaway nginx) must pass.
- Evidence: nginx access log shows viewer addresses, not Cloudflare addresses, for requests through Cloudflare.

### (4) Every per-IP limit still counts per viewer

With the gate on in DEV and requests through Cloudflare from two different viewer addresses:

- logins (auth, agency portal), password reset and verification mails: one viewer's lockout does not lock the other;
- checkout / status rate rules (`app.payments.service.RATE_RULES`);
- uploads and previews, the #263 signed-URL and #264 grant / daily limits;
- nginx's `hyperchat_public` and webhook zones (step 3);
- security events and audit rows record the viewer address, not an edge address.

A viewer address equal to a Cloudflare edge in any of these is a failure (step 3 or `CLOUDFLARE_RANGES` is wrong).

### (5) WebSocket and long-lived paths through the proxy

- Realtime and OBS (`/api/v1/realtime/`, `/api/v1/obs/`): the overlay, the audio queue claim, the Media Source audio
  and the realtime channel authorization work through Cloudflare; OBS URLs carry `?token=`, so confirm Cloudflare's
  logs and any Cloudflare feature (cache, analytics) never store the query string, and that these paths bypass
  caching.
- Any WebSocket upgrade the app serves (the middleware already treats `websocket` scopes like HTTP) connects and
  stays up past Cloudflare's idle timeout.
- Provider webhooks (Razorpay, Stripe, Didit, Telegram, Discord) still arrive and verify; bodies are not altered.

### (6) `XX` and `T1` give Razorpay only

- Unit evidence: `test_unknown_or_malformed_countries_are_unknown`.
- Live evidence: a request over Tor (Cloudflare sends `T1`) and, where possible, one Cloudflare cannot place (`XX`)
  are offered Razorpay only; a `gateway=stripe` checkout answers 403 `gateway_unavailable`.

## Turning the gate on (after all six pass and the owner's go)

1. `HYPERCHAT_CLOUDFLARE_TRUST_ENABLED=true` in the environment file, `HYPERCHAT_PAYMENT_STATIC_COUNTRY` unset.
2. Restart the API; repeat (2), (4) and (6) against the running service.
3. Rollback: set it back to false (or remove it) and restart. Nothing is stored by this reader, so there is
   nothing to undo in the database.
