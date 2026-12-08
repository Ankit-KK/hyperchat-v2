import { createHash, timingSafeEqual } from "node:crypto";
import { revalidateTag } from "next/cache";
import { creatorTag } from "../../../lib/api";
import { hostMap, normalizeHost } from "../../../lib/hosts";
import { SLUG } from "../../(public)/[slug]/creator";

// docs/frontend-revalidation.md: the backend worker posts {"slug"} here when a creator's public data changes.
// Server to server only: no session, cookie or CORS. The 60 s cache stays the fallback.

const headers = { "cache-control": "no-store" };
const answer = (status: number, body?: object) =>
  body ? Response.json(body, { status, headers }) : new Response(null, { status, headers });

/** Constant time over equal-length digests; an unset or empty secret never matches. */
function authorized(header: string | null, secret: string | undefined): boolean {
  const match = /^Bearer (.+)$/.exec(header ?? "");
  if (!secret || !match) return false;
  const digest = (value: string) => createHash("sha256").update(value).digest();
  return timingSafeEqual(digest(match[1]!), digest(secret));
}

export async function POST(request: Request): Promise<Response> {
  // Mapped public hosts only (the apex and DEV's public names). The other zones never reach this file (the proxy
  // rewrites their paths); an unmapped host (a *.vercel.app URL) also lands in the public zone, so it is refused here.
  const host = request.headers.get("host");
  if (!host || hostMap().get(normalizeHost(host)) !== "public") return answer(404);

  if (!authorized(request.headers.get("authorization"), process.env.HYPERCHAT_REVALIDATE_SECRET)) {
    return answer(401);
  }

  let slug: unknown;
  try {
    slug = ((await request.json()) as { slug?: unknown } | null)?.slug;
  } catch {
    return answer(400);
  }
  if (typeof slug !== "string" || !SLUG.test(slug)) return answer(400);

  // Next.js 16: { expire: 0 } makes the next request a blocking miss (no stale page); checked under `next start`.
  revalidateTag(creatorTag(slug), { expire: 0 });
  return answer(200, { revalidated: true }); // unknown slugs too: the answer never says which creators exist
}
