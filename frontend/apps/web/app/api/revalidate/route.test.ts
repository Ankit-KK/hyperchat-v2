import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const revalidateTag = vi.fn();
vi.mock("next/cache", () => ({ revalidateTag: (...args: unknown[]) => revalidateTag(...args) }));

const { POST } = await import("./route");

const SECRET = "a".repeat(64);

function post(
  body: unknown,
  { auth = `Bearer ${SECRET}`, host = "hyperchat.space" }: { auth?: string | null; host?: string } = {},
) {
  const headers: Record<string, string> = { host, "content-type": "application/json" };
  if (auth !== null) headers.authorization = auth;
  return POST(
    new Request("http://localhost/api/revalidate", {
      method: "POST",
      headers,
      body: typeof body === "string" ? body : JSON.stringify(body),
    }),
  );
}

beforeEach(() => {
  vi.stubEnv("HYPERCHAT_REVALIDATE_SECRET", SECRET);
  vi.stubEnv("WEB_HOST_MAP", "");
  revalidateTag.mockClear();
});
afterEach(() => vi.unstubAllEnvs());

describe("POST /api/revalidate", () => {
  it("expires the creator's tag at once and answers 200, uncached", async () => {
    const response = await post({ slug: "mira" });
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ revalidated: true });
    expect(response.headers.get("cache-control")).toBe("no-store");
    expect(revalidateTag).toHaveBeenCalledExactlyOnceWith("creator:mira", { expire: 0 });
  });

  it("answers 200 for a slug that may not exist, so the answer reveals nothing", async () => {
    expect((await post({ slug: "nobody-here_1" })).status).toBe(200);
  });

  it.each([
    ["no header", null],
    ["a wrong secret", `Bearer ${"b".repeat(64)}`],
    ["a prefix of the secret", `Bearer ${SECRET.slice(0, 32)}`],
    ["the secret without Bearer", SECRET],
    ["an empty bearer", "Bearer "],
    ["another scheme", `Basic ${SECRET}`],
  ])("answers 401 with no body for %s", async (_, auth) => {
    const response = await post({ slug: "mira" }, { auth });
    expect(response.status).toBe(401);
    expect(await response.text()).toBe("");
    expect(revalidateTag).not.toHaveBeenCalled();
  });

  it("refuses every request when the secret is unset or empty (fails closed)", async () => {
    for (const value of [undefined, ""]) {
      vi.stubEnv("HYPERCHAT_REVALIDATE_SECRET", value);
      expect((await post({ slug: "mira" }, { auth: "Bearer " })).status).toBe(401);
      expect((await post({ slug: "mira" }, { auth: "Bearer undefined" })).status).toBe(401);
    }
    expect(revalidateTag).not.toHaveBeenCalled();
  });

  it("checks the secret before the body: a bad body without the secret is 401", async () => {
    expect((await post("not json", { auth: null })).status).toBe(401);
  });

  it.each([
    ["not JSON", "{"],
    ["JSON null", "null"],
    ["no slug", {}],
    ["a number", { slug: 7 }],
    ["upper case", { slug: "Mira" }],
    ["a leading dash", { slug: "-mira" }],
    ["a slash", { slug: "mira/x" }],
    ["a dot", { slug: "../mira" }],
    ["65 characters", { slug: "a".repeat(65) }],
    ["empty", { slug: "" }],
  ])("answers 400 for %s", async (_, body) => {
    expect((await post(body)).status).toBe(400);
    expect(revalidateTag).not.toHaveBeenCalled();
  });

  it("accepts the slug rule's limits", async () => {
    expect((await post({ slug: "a".repeat(64) })).status).toBe(200);
    expect((await post({ slug: "0_a-b" })).status).toBe(200);
  });

  it.each(["hyperchat.space", "quicktestspace.site", "app.quicktestspace.site", "localhost:3000"])(
    "is served on the mapped public host %s",
    async (host) => {
      expect((await post({ slug: "mira" }, { host })).status).toBe(200);
    },
  );

  it.each([
    "dashboard.hyperchat.space",
    "auth.hyperchat.space",
    "overlay.hyperchat.space",
    "x.vercel.app",
    "",
  ])("answers 404 on any other host (%s), before the secret is checked", async (host) => {
    expect((await post({ slug: "mira" }, { host })).status).toBe(404);
    expect((await post({ slug: "mira" }, { host, auth: null })).status).toBe(404);
    expect(revalidateTag).not.toHaveBeenCalled();
  });
});
