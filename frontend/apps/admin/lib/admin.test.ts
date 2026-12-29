import { readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, it, vi } from "vitest";

const post = vi.fn<(...args: unknown[]) => Promise<unknown>>(async () => ({
  ok: true,
  status: 200,
  data: { sessions_revoked: 1 },
}));
vi.mock("./api", () => ({ adminApi: { post } }));
const { outcomeOf, users } = await import("./admin");

it("waits longer for the end of a user's sessions than the database lets it wait for one lock", async () => {
  const roles = readFileSync(join(import.meta.dirname, "../../../../deploy/postgres/roles.sql"), "utf-8");
  const limit = /^ALTER ROLE hyperchat_auth\s+SET statement_timeout = '(\d+)s';$/m.exec(roles)![1];
  await users.revokeSessions("u2");
  const [path, , options] = post.mock.calls[0]!;
  expect(path).toBe("/api/v1/admin/users/{user_id}/sessions/revoke");
  expect(options).toMatchObject({ params: { user_id: "u2" } });
  expect((options as { timeoutMs?: number }).timeoutMs ?? 10_000).toBeGreaterThan(Number(limit) * 1000);
});

it("still calls any other 503 unclear", () => {
  const error = { kind: "http" as const, status: 503, error: "x", code: null };
  expect(outcomeOf({ ok: false, error }).kind).toBe("unsure");
});
