// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { readdirSync } from "node:fs";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PublicOriginProvider } from "../../../components/public-origin";

const calls: string[] = [];
let answers: Record<string, unknown> = {};
const ok = (data: unknown) => ({ ok: true, status: 200, data });
const get = vi.fn(async (path: string) => {
  calls.push(path);
  return answers[path] ?? ok({});
});
vi.mock("../../../lib/browser-api", () => ({
  browserApi: {
    session: async () => ok({ user: { email: "a@example.invalid" }, csrf_token: "t" }),
    logout: vi.fn(),
    get,
    post: vi.fn(),
  },
}));
const { default: DashboardShell } = await import("./page");

const LIST = "/api/v1/me/streamers";
const TERMS = "/api/v1/me/terms";
const pages = [
  { id: "c1", slug: "first", name: "First Page" },
  { id: "c2", slug: "second", name: "Second Page" },
];
const terms = (complete: boolean) =>
  ok({
    is_admin: false,
    complete,
    documents: complete
      ? []
      : [
          {
            document_key: "creator_terms",
            action: "accepted",
            version: "2026-10-24",
            sha256: "a".repeat(64),
            public_path: "/terms-and-conditions",
            published_at: "2026-10-23T18:30:00Z",
            effective_at: "2026-11-06T18:30:00Z",
            satisfied: false,
          },
        ],
  });
/** Every read a signed-in account may make without its legal records (docs/legal-acceptance.md). */
const OPEN_READS = [LIST, TERMS, "/api/v1/me/kyc"];

function visit(pathname: string) {
  vi.stubGlobal("location", { origin: "https://dashboard.quicktestspace.site", pathname, search: "" });
  render(
    <PublicOriginProvider value="https://quicktestspace.site">
      <DashboardShell />
    </PublicOriginProvider>,
  );
}
const noCreatorContent = () => {
  expect(screen.queryByRole("navigation", { name: "Dashboard sections" })).toBeNull();
  expect(screen.queryByText(/First Page|Second Page/)).toBeNull();
  expect(calls.filter((path) => !OPEN_READS.includes(path))).toEqual([]);
};

beforeEach(() => {
  calls.length = 0;
  answers = { [LIST]: ok({ is_admin: false, streamers: pages }), [TERMS]: terms(false) };
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("the legal gate in the dashboard shell", () => {
  it("shows an account that has not recorded them no creator content and no creator to switch to", async () => {
    visit("/");
    await screen.findByText("Review the current legal documents");
    noCreatorContent();
    expect(screen.queryByRole("combobox")).toBeNull();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeTruthy();
  });

  // Direct navigation: the dashboard host serves only these pages (every other path is not found). page.tsx holds all
  // creator content behind the gate; kyc/return reads only /me/kyc, open without records. A new page fails here until
  // it is checked against the gate.
  it("has no dashboard page that could go around the gate", () => {
    const found = (readdirSync("app/(dashboard)/dashboard", { recursive: true }) as string[])
      .map((file) => file.replaceAll("\\", "/"))
      .filter((file) => /(^|\/)(page|route|default)\.(ts|tsx|js|jsx)$/.test(file))
      .sort();
    expect(found).toEqual(["kyc/return/page.tsx", "page.tsx"]);
  });

  it("renders nothing of the dashboard while the decision is still being read", async () => {
    answers[TERMS] = new Promise(() => {});
    visit("/");
    await waitFor(() => expect(calls).toContain(TERMS));
    noCreatorContent();
  });

  it("opens for an account with no creator page without reading its legal status", async () => {
    answers[LIST] = ok({ is_admin: false, streamers: [] });
    visit("/");
    await screen.findByText("This account has no creator page yet.");
    expect(screen.queryByText("Review the current legal documents")).toBeNull();
    expect(calls).not.toContain(TERMS);
  });

  it("stays closed, never 'no creator', when the creator list cannot be read", async () => {
    answers[LIST] = { ok: false, error: { kind: "network", error: "The API could not be reached" } };
    visit("/");
    await screen.findByText(/Your creator pages could not be loaded/);
    expect(screen.queryByText("This account has no creator page yet.")).toBeNull();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
    noCreatorContent();
  });

  it("opens on exactly the creators the decision was made on, reading the list once", async () => {
    answers[TERMS] = terms(true);
    answers["/api/v1/me/onboarding"] = ok({ creators: [] });
    answers["/api/v1/me/kyc"] = ok({ owns_creator: false });
    visit("/");
    await screen.findByRole("navigation", { name: "Dashboard sections" });
    expect(screen.getByRole("combobox").textContent).toBe("First PageSecond Page");
    expect(calls.filter((path) => path === LIST)).toHaveLength(1);
  });
});
