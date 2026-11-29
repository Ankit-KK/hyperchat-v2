# Frontend revalidation (G7)

PDP v2.0 section 5.6 asks that a creator page shows its changes without waiting for the cache (decision Q9: "add after
soak"). The Next.js creator page (`frontend/apps/web/app/(public)/[slug]`) fetches the creator, `/pricing` and `/goal`
with a 60 s revalidate (`lib/api.ts`). With G7, the backend worker asks the frontend to revalidate `/{slug}` as soon as
that creator's public data changes. The 60 s expiry stays as the fallback.

## Backend (built: `app.public.revalidate`, a worker loop)

- **What counts as a change:**
  - The `streamers` row's `updated_at` moved. That covers profile, branding, images, pricing, switches, goal and
    status (activation, suspension). A voice-tier change also marks the row.
  - The creator's soundboard terms acceptance changed. That decides the public soundboard switch.
- **How changes are read:** every `HYPERCHAT_FRONTEND_REVALIDATE_POLL_SECONDS` (10) the loop reads the creators that
  changed in the last 10 minutes and posts each new change once. Reading the database, rather than hooking every
  write path, means no API request waits on the frontend and no write path can forget to call it.
- **Retries:** a non-2xx answer or no connection is retried on the next passes, up to 5 times per change. After that
  the change is dropped and logged, and the page's 60 s cache still expires.
- **Configuration** (worker environment, see `deploy/api.env.example`): `HYPERCHAT_FRONTEND_REVALIDATE_URL` and
  `HYPERCHAT_FRONTEND_REVALIDATE_SECRET`. The loop is off unless both are set.
  - The URL must be https, or http only on localhost, with no credentials, query or fragment.
  - The secret must be at least 32 characters. Generate it with `openssl rand -hex 32`.
  - The secret is never logged. Logs carry the slug and the status code only.
- **Out of scope:** platform-wide changes (platform voice tiers, the platform soundboard, the daily exchange rates)
  are not pushed. They show within the 60 s expiry.

## The route the frontend implements (not built yet)

```
POST <HYPERCHAT_FRONTEND_REVALIDATE_URL>        proposed: https://hyperchat.space/api/revalidate (apex host)
Authorization: Bearer <secret>
Content-Type: application/json

{"slug": "<creator slug>"}
```

- **Secret:** the same value as the backend's, read from a server-only environment variable such as
  `HYPERCHAT_REVALIDATE_SECRET`. Never use a `NEXT_PUBLIC_` variable. Compare it in constant time
  (`crypto.timingSafeEqual` over equal-length buffers).
  - On a mismatch, or a missing header, answer `401` with no detail.
- **Slug:** accept only `^[a-z0-9][a-z0-9_-]{0,63}$`. Anything else, or a body that isn't that JSON, gets `400`.
- **Action:**
  1. `revalidateTag("creator:" + slug)`. The creator page's fetches of `/public/streamers/{slug}`, `/pricing` and
     `/goal`, and the Open Graph image, carry `next: { revalidate: 60, tags: ["creator:" + slug] }`.
  2. Also `revalidatePath("/" + slug)`.
- **Answer:** `200 {"revalidated": true}`, for unknown slugs too. Revalidating a path that doesn't exist is harmless,
  and this way the answer doesn't reveal which slugs exist.
- **Methods:** POST only. The answer is never cached. Send no redirect: the backend doesn't follow redirects and
  counts one as a failure.
- **Host:** serve the route on the apex host only. Optionally, nginx can allow it only from the API host's address.

The route needs no session, cookie or CORS: only the worker calls it, server to server.
