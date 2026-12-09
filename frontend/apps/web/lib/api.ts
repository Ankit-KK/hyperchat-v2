import { createApiClient, DEV_API_BASE_URL } from "@hyperchat/api-client";

/** Inlined at build time. Every non-production build uses the DEV API (frontend/README.md). */
export const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL || DEV_API_BASE_URL;
export const API_ORIGIN = new URL(API_BASE_URL).origin;

/**
 * For server components: public, anonymous reads only (the session cookie never reaches this host). Answers are
 * cached for 60 s, matching the API's own public cache, so page views do not each hit the API from shared IPs.
 * `fresh` skips the cache: for an answer whose signed picture URLs have expired (Next serves a stale entry first).
 * `tags` name the cache entries so POST /api/revalidate can expire them before the 60 s.
 */
export function serverApi({ fresh = false, tags }: { fresh?: boolean; tags?: string[] } = {}) {
  const init: RequestInit = fresh ? { cache: "no-store" } : { next: { revalidate: 60, tags } };
  return createApiClient({ baseUrl: API_BASE_URL, timeoutMs: 5_000, init });
}

/** The cache tag of one creator's public reads (creator, pricing, goal), expired by POST /api/revalidate. */
export const creatorTag = (slug: string) => `creator:${slug}`;
