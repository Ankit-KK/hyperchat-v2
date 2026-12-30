import { readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, it, vi } from "vitest";

const send = vi.fn<(...args: unknown[]) => Promise<unknown>>(async () => ({
  ok: true,
  status: 200,
  data: { sessions_revoked: 1 },
}));
vi.mock("./api", () => ({ adminApi: { post: send, patch: send, put: send } }));
const { admin, creators, outcomeOf, users } = await import("./admin");

const U = "/api/v1/admin/users/{user_id}";
const C = "/api/v1/admin/creators/{streamer_id}";
const A = "/api/v1/admin/applications/{signup_id}";
type Call = [name: string, route: string, call: () => Promise<unknown>];
it.each<Call>([
  ["the end of a user's sessions", `${U}/sessions/revoke`, () => users.revokeSessions("u2")],
  ["an account change", U, () => users.change("u2", { is_active: false }, null)],
  ["an address change", `${U}/email`, () => users.email("u2", "new@example.invalid", null)],
  [
    "an owner transfer",
    "/api/v1/admin/creators/{streamer_id}/owner/transfer",
    () => creators.transferOwner("c1", { user_id: "u3", expected_owner_id: "u2" }, null),
  ],
  ["an approved application", `${A}/approve`, () => admin.approve("s1", { slug: "new", name: "New" }, null)],
  ["a rejected application", `${A}/reject`, () => admin.reject("s1", "a reason", null)],
  ["a reopened application", `${A}/reopen`, () => admin.reopen("s1", null, null)],
  ["a note", `${A}/notes`, () => admin.note("s1", "a note")],
  ["an application's invitation", `${A}/invite`, () => admin.invite("s1", null)],
  ["a withdrawn invitation", "/api/v1/admin/invites/{invite_id}/revoke", () => admin.revokeInvite("i1")],
  [
    "a new invitation",
    "/api/v1/auth/invites",
    () => admin.createInvite({ email: "new@example.invalid", role: "user", streamer_id: null }, null),
  ],
  ["a first owner", `${C}/owner`, () => creators.assignOwner("c1", "u3", null)],
  [
    "a new creator",
    "/api/v1/admin/creators",
    () =>
      creators.create({ slug: "new-creator", name: "New" } as Parameters<typeof creators.create>[0], null),
  ],
  ["the soundboard switch", `${C}/soundboard`, () => creators.soundboard("c1", true, null)],
  ...(["activate", "suspend", "reactivate"] as const).map((action): Call => [
    `a creator's status: ${action}`,
    `${C}/${action}`,
    () => creators.status("c1", action, { expected_status: "active", reason: null }, null),
  ]),
])("waits longer for %s than the database lets it wait for one lock", async (_name, route, call) => {
  send.mockClear();
  const roles = readFileSync(join(import.meta.dirname, "../../../../deploy/postgres/roles.sql"), "utf-8");
  const limits = ["auth", "app", "lifecycle"].map((role) =>
    Number(
      new RegExp(`^ALTER ROLE hyperchat_${role}\\s+SET statement_timeout = '(\\d+)s';$`, "m").exec(roles)![1],
    ),
  );
  await call();
  const [path, , options] = send.mock.calls[0]!;
  expect(path).toBe(route);
  if (route.includes("{")) expect(options).toMatchObject({ params: expect.anything() });
  expect((options as { timeoutMs?: number }).timeoutMs ?? 10_000).toBeGreaterThan(Math.max(...limits) * 1000);
});

it.each(["sessions_busy", "change_busy"])("takes the API's word that nothing was changed: %s", (code) => {
  const error = { kind: "http" as const, status: 503, error: "Nothing was changed.", code };
  expect(outcomeOf({ ok: false, error })).toEqual({ kind: "refused", text: "Nothing was changed." });
});

it("still calls any other 503 unclear", () => {
  const error = { kind: "http" as const, status: 503, error: "x", code: null };
  expect(outcomeOf({ ok: false, error }).kind).toBe("unsure");
});
