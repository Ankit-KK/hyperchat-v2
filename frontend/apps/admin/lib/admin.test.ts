import { readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, it, vi } from "vitest";

const send = vi.fn<(...args: unknown[]) => Promise<unknown>>(async () => ({
  ok: true,
  status: 200,
  data: { sessions_revoked: 1 },
}));
vi.mock("./api", () => ({ adminApi: { post: send, patch: send, put: send } }));
const { creators, outcomeOf, users } = await import("./admin");

const U = "/api/v1/admin/users/{user_id}";
it.each([
  ["the end of a user's sessions", `${U}/sessions/revoke`, () => users.revokeSessions("u2")],
  ["an account change", U, () => users.change("u2", { is_active: false }, null)],
  ["an address change", `${U}/email`, () => users.email("u2", "new@example.invalid", null)],
  [
    "an owner transfer",
    "/api/v1/admin/creators/{streamer_id}/owner/transfer",
    () => creators.transferOwner("c1", { user_id: "u3", expected_owner_id: "u2" }, null),
  ],
])("waits longer for %s than the database lets it wait for one lock", async (_name, route, call) => {
  send.mockClear();
  const roles = readFileSync(join(import.meta.dirname, "../../../../deploy/postgres/roles.sql"), "utf-8");
  const limit = /^ALTER ROLE hyperchat_auth\s+SET statement_timeout = '(\d+)s';$/m.exec(roles)![1];
  await call();
  const [path, , options] = send.mock.calls[0]!;
  expect(path).toBe(route);
  expect(options).toMatchObject({ params: expect.anything() });
  expect((options as { timeoutMs?: number }).timeoutMs ?? 10_000).toBeGreaterThan(Number(limit) * 1000);
});

it.each(["sessions_busy", "change_busy"])("takes the API's word that nothing was changed: %s", (code) => {
  const error = { kind: "http" as const, status: 503, error: "Nothing was changed.", code };
  expect(outcomeOf({ ok: false, error })).toEqual({ kind: "refused", text: "Nothing was changed." });
});

it("still calls any other 503 unclear", () => {
  const error = { kind: "http" as const, status: 503, error: "x", code: null };
  expect(outcomeOf({ ok: false, error }).kind).toBe("unsure");
});
