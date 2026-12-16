/**
 * Expectations that differ on the deployed DEV website (E2E_DEV=1). There nginx owns X-Robots-Tag: it hides the apps'
 * value and sets "noindex, nofollow" on every response (deploy/nginx/snippets/hyperchat-frontend-server.conf), so
 * even a creator page, which the app lets search engines index, carries it. Elsewhere the app's own value is checked.
 */
export const DEV = process.env.E2E_DEV === "1";
export const DEV_ROBOTS = "noindex, nofollow";

/** The X-Robots-Tag a response must carry: the app's value, or nginx's on DEV. */
export const robots = (app: string | undefined) => (DEV ? DEV_ROBOTS : app);

/**
 * Creator pages are always canonical on the production apex (owner decision R3, apps/web/app/(public)/[slug]/creator.ts),
 * also on DEV: the canonical tells search engines where the page lives, and DEV is never indexed. So this stays
 * https://hyperchat.space/<slug> in every mode.
 */
export const CANONICAL_ORIGIN = "https://hyperchat.space";
