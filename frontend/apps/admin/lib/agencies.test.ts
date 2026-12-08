import { describe, expect, it, vi } from "vitest";

const asked: unknown[] = [];
vi.mock("./api", () => ({
  adminApi: {
    get: async (path: string, opts: { query: { limit: string; offset: string } }) => {
      asked.push([path, opts.query]);
      const n = opts.query.offset === "0" ? 200 : opts.query.offset === "200" ? 200 : 7;
      return {
        ok: true,
        status: 200,
        data: { agencies: Array.from({ length: n }, (_, i) => ({ id: `${opts.query.offset}-${i}` })) },
      };
    },
  },
}));
const { partners } = await import("./admin");

describe("every agency for the invoice screens", () => {
  it("reads pages of 200 until a short one, so no agency past the first page is missing", async () => {
    const result = await partners.allAgencies();
    expect(result.ok && result.data.agencies.length).toBe(407);
    expect(asked).toEqual([
      ["/api/v1/admin/agencies", { limit: "200", offset: "0" }],
      ["/api/v1/admin/agencies", { limit: "200", offset: "200" }],
      ["/api/v1/admin/agencies", { limit: "200", offset: "400" }],
    ]);
  });
});
