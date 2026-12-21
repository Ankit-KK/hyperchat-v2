// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { PublicOriginProvider } from "../../../components/public-origin";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result> = {};
let block: (() => void) | null = null;
const PAGE = { id: "c1", slug: "first", name: "First" };
let creators: () => Result | Promise<Result>;
let creatorReads = 0;
vi.mock("./creator-api", () => ({
  creatorApi: {
    creators: async () => {
      creatorReads += 1;
      return creators();
    },
  },
  legalApi: Object.fromEntries(
    ["status", "record"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
  onLegalBlock: (listener: () => void) => {
    block = listener;
    return () => (block = null);
  },
}));
vi.mock("./onboarding", () => ({ KycCard: () => <p>identity verification card</p> }));
const { LegalGate } = await import("./legal");

const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
const refuse = (status: number, code: string): Result => ({
  ok: false,
  error: { kind: "http", status, error: `refused: ${code}`, code },
});
const SHA = "0bd4c21d".padEnd(64, "a");
const doc = (key: string, action: string, over: object = {}) => ({
  document_key: key,
  action,
  version: "2026-10-24",
  sha256: SHA,
  public_path: key === "creator_terms" ? "/terms-and-conditions" : `/${key.replace("_", "-")}`,
  published_at: "2026-10-23T18:30:00Z",
  effective_at: "2026-11-06T18:30:00Z",
  satisfied: false,
  ...over,
});
const status = (docs: object[], complete = false) => ({ is_admin: false, complete, documents: docs });
const all = () => [
  doc("creator_terms", "accepted"),
  doc("privacy_policy", "acknowledged"),
  doc("refund_policy", "acknowledged"),
];
const names = () => calls.map((c) => c.name);

beforeEach(() => {
  calls.length = 0;
  block = null;
  creatorReads = 0;
  creators = () => ({ ok: true, status: 200, data: { is_admin: false, streamers: [PAGE] } });
  answers = { status: () => ok(status(all())), record: () => ok(status(all())) };
});
afterEach(cleanup);

function show(home: string | null = "https://quicktestspace.site") {
  const ui = (node: ReactNode) => <PublicOriginProvider value={home}>{node}</PublicOriginProvider>;
  render(ui(<LegalGate>{() => <p>the dashboard</p>}</LegalGate>));
}
const row = (name: string) => screen.getByText(name, { selector: "p.font-medium" }).closest("li")!;

describe("legal documents screen (L-B)", () => {
  it("shows the Account node in every closed state and leaves it to the dashboard once open", async () => {
    let answer: (r: Result) => void = () => {};
    answers.status = () => new Promise<Result>((resolve) => (answer = resolve)) as unknown as Result;
    const gate = () => (
      <PublicOriginProvider value="https://quicktestspace.site">
        <LegalGate account={<p>account section</p>}>{() => <p>the dashboard</p>}</LegalGate>
      </PublicOriginProvider>
    );
    for (const reply of [refuse(503, "legal_registry_unavailable"), ok(status(all()))]) {
      render(gate());
      expect(screen.getByText("account section")).toBeTruthy(); // loading
      await act(async () => {}); // the creator list is read first, then the status
      await act(async () => answer(reply));
      expect(screen.getByRole("heading", { name: /legal documents/i })).toBeTruthy();
      expect(screen.getByText("account section")).toBeTruthy();
      expect(screen.queryByText("the dashboard")).toBeNull();
      cleanup();
    }
    render(gate());
    await act(async () => {});
    await act(async () => answer(ok(status([], true))));
    expect(screen.getByText("the dashboard")).toBeTruthy();
    expect(screen.queryByText("account section")).toBeNull();
  });

  it("lists every outstanding document with its link, version and date; nothing ticked, no accept-all", async () => {
    show();
    await screen.findByText("Review the current legal documents");
    expect(screen.queryByText("the dashboard")).toBeNull();
    const terms = within(row("Creator Terms"));
    expect(terms.getByRole("link", { name: "Read the Creator Terms" }).getAttribute("href")).toBe(
      "https://quicktestspace.site/terms-and-conditions",
    );
    expect(terms.getByText(/version 2026-10-24, in effect from 7 November 2026/)).toBeTruthy();
    expect((terms.getByRole("checkbox") as HTMLInputElement).checked).toBe(false);
    expect(terms.getByRole("button", { name: "Accept the Creator Terms" }).matches(":disabled")).toBe(true);
    expect(screen.getAllByRole("checkbox")).toHaveLength(1); // notices are never ticked as consent
    expect(screen.getByRole("button", { name: "I have reviewed the Privacy Policy" })).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "I have reviewed the Cancellation and Refund Policy" }),
    ).toBeTruthy();
    expect(screen.queryByRole("button", { name: /all/i })).toBeNull();
    expect(
      screen.getByText(/If your page is already live, it keeps taking donations, your alerts keep playing/),
    ).toBeTruthy();
    expect(screen.getByText("identity verification card")).toBeTruthy(); // KYC stays reachable
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("accepts the terms with their own box, sending exactly what was shown, one document per request", async () => {
    show();
    await screen.findByText("Review the current legal documents");
    const terms = within(row("Creator Terms"));
    fireEvent.click(terms.getByRole("checkbox"));
    answers.record = () =>
      ok(status([doc("creator_terms", "accepted", { satisfied: true }), ...all().slice(1)]));
    await act(async () => {
      fireEvent.click(terms.getByRole("button", { name: "Accept the Creator Terms" }));
    });
    expect(calls.filter((c) => c.name === "record")).toHaveLength(1);
    expect(calls.find((c) => c.name === "record")!.args[0]).toMatchObject({
      document_key: "creator_terms",
      action: "accepted",
      version: "2026-10-24",
      sha256: SHA,
    });
    expect(within(row("Creator Terms")).getByText("Accepted.")).toBeTruthy();
    expect(screen.queryByText("the dashboard")).toBeNull(); // two notices are still outstanding
  });

  it("opens the dashboard once the last notice is reviewed", async () => {
    answers.status = () =>
      ok(
        status([
          doc("creator_terms", "accepted", { satisfied: true }),
          doc("privacy_policy", "acknowledged"),
        ]),
      );
    answers.record = () => ok(status([], true));
    show();
    const reviewed = await screen.findByRole("button", { name: "I have reviewed the Privacy Policy" });
    await act(async () => {
      fireEvent.click(reviewed);
    });
    expect(calls.find((c) => c.name === "record")!.args[0]).toMatchObject({ document_key: "privacy_policy" });
    expect(screen.getByText("the dashboard")).toBeTruthy();
  });

  it("on a version mismatch reads the documents again, says why, and never sends again by itself", async () => {
    show();
    await screen.findByText("Review the current legal documents");
    answers.record = () => refuse(409, "legal_version_mismatch");
    answers.status = () =>
      ok(status([doc("creator_terms", "accepted", { version: "2026-12-01" }), ...all().slice(1)]));
    fireEvent.click(within(row("Creator Terms")).getByRole("checkbox"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Accept the Creator Terms" }));
    });
    expect(names()).toEqual(["status", "record", "status"]);
    expect(await screen.findByText(/The Creator Terms changed since it was shown/)).toBeTruthy();
    const terms = within(row("Creator Terms"));
    expect(terms.getByText(/.version 2026-12-01, in effect/)).toBeTruthy();
    expect((terms.getByRole("checkbox") as HTMLInputElement).checked).toBe(false); // asked again
  });

  it("keeps the dashboard closed and the document listed when a version is missing", async () => {
    answers.status = () =>
      ok(
        status([
          doc("creator_terms", "accepted", { version: null, sha256: null, public_path: null }),
          ...all().slice(1),
        ]),
      );
    show();
    await screen.findByText("Review the current legal documents");
    expect(within(row("Creator Terms")).getByText(/not available right now/)).toBeTruthy();
    expect(within(row("Creator Terms")).queryByRole("button")).toBeNull();
    expect(screen.getAllByText(/your dashboard cannot open yet/)).toHaveLength(1);
    expect(screen.queryByText("the dashboard")).toBeNull();
  });

  it("says the documents are unavailable on a 503 or no answer, with a retry the creator presses", async () => {
    answers.status = () => refuse(503, "legal_registry_unavailable");
    show();
    expect(await screen.findByText(/legal documents are not available right now/)).toBeTruthy();
    expect(screen.queryByText("the dashboard")).toBeNull();
    expect(screen.getByText("identity verification card")).toBeTruthy();
    answers.status = () => ok(status([], true));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    });
    expect(screen.getByText("the dashboard")).toBeTruthy();
    expect(names()).toEqual(["status", "status"]);
  });

  it("treats a page it cannot link as unavailable", async () => {
    show(null);
    await screen.findByText("Review the current legal documents");
    expect(screen.queryByRole("checkbox")).toBeNull();
    expect(screen.queryByRole("link")).toBeNull();
  });

  it("brings the screen back when a creator route refuses mid-session", async () => {
    answers.status = () => ok(status([], true));
    show();
    await screen.findByText("the dashboard");
    answers.status = () => ok(status(all()));
    await act(async () => block!());
    expect(screen.queryByText("the dashboard")).toBeNull();
    expect(
      screen.getByText(/Please review the current legal documents to keep using your dashboard/),
    ).toBeTruthy();
    expect(screen.getByRole("button", { name: "Accept the Creator Terms" })).toBeTruthy();
  });

  it("does not open again on a refusal the status read cannot explain", async () => {
    answers.status = () => ok(status([], true));
    show();
    await screen.findByText("the dashboard");
    await act(async () => block!()); // the read still says complete: no loop, a retry instead
    expect(screen.queryByText("the dashboard")).toBeNull();
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });
});

describe("who the screen asks (the creator list decides, as the API gates only creator routes)", () => {
  const list = (streamers: object[], is_admin = false) => ok({ is_admin, streamers });

  it("opens with no creator page whatever the legal status would say, and does not read it", async () => {
    for (const answer of [ok(status(all())), refuse(503, "legal_registry_unavailable")]) {
      answers.status = () => answer;
      creators = () => list([]);
      show();
      expect(await screen.findByText("the dashboard")).toBeTruthy();
      cleanup();
    }
    expect(names()).toEqual([]);
  });

  // Owner or linked account; the list carries no status, so a suspended creator's account is one of these too.
  it("keeps an account with a creator page closed until all three documents are recorded", async () => {
    const done = new Set<string>();
    const now = () => all().map((d) => ({ ...d, satisfied: done.has(d.document_key) }));
    answers.status = () => ok(status(now()));
    answers.record = (shown) => {
      done.add((shown as { document_key: string }).document_key);
      return ok(status(now(), done.size === 3));
    };
    show();
    await screen.findByText("Review the current legal documents");
    fireEvent.click(within(row("Creator Terms")).getByRole("checkbox"));
    for (const button of [
      "Accept the Creator Terms",
      "I have reviewed the Privacy Policy",
      "I have reviewed the Cancellation and Refund Policy",
    ]) {
      expect(screen.queryByText("the dashboard")).toBeNull();
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: button }));
      });
    }
    expect(screen.getByText("the dashboard")).toBeTruthy();
  });

  it("opens for an administrator, with or without a creator page", async () => {
    answers.status = () => ok({ is_admin: true, complete: true, documents: all() });
    for (const pages of [[], [PAGE]]) {
      creators = () => list(pages, true);
      show();
      expect(await screen.findByText("the dashboard")).toBeTruthy();
      cleanup();
    }
  });

  it.each([
    ["no answer", { ok: false as const, error: { kind: "network", error: "unreachable" } }],
    ["a server error", refuse(500, "internal")],
    ["a lost session", { ok: false as const, error: { kind: "unauthorized", error: "Not signed in" } }],
  ])("never opens when the creator list fails (%s), and retries only when asked", async (_name, failed) => {
    answers.status = () => ok(status([], true));
    creators = () => failed;
    show();
    const retry = await screen.findByRole("button", { name: "Try again" });
    expect(screen.queryByText("the dashboard")).toBeNull();
    expect(names()).toEqual([]);
    creators = () => list([PAGE]);
    await act(async () => {
      fireEvent.click(retry);
    });
    expect(screen.getByText("the dashboard")).toBeTruthy();
  });

  it("asks for nothing and shows nothing once the screen has gone", async () => {
    let answer: (r: Result) => void = () => {};
    creators = () => new Promise<Result>((resolve) => (answer = resolve)) as unknown as Result;
    const { unmount } = render(
      <PublicOriginProvider value="https://quicktestspace.site">
        <LegalGate>{() => <p>the dashboard</p>}</LegalGate>
      </PublicOriginProvider>,
    );
    unmount();
    await act(async () => answer(list([PAGE])));
    expect(names()).toEqual([]); // the legal status is not read for a screen that is gone
  });

  it("asks an account that was given a creator page once a creator call refuses", async () => {
    creators = () => list([]);
    show();
    await screen.findByText("the dashboard");
    creators = () => list([PAGE]);
    await act(async () => block!());
    expect(screen.queryByText("the dashboard")).toBeNull();
    expect(screen.getByRole("button", { name: "Accept the Creator Terms" })).toBeTruthy();
    expect(creatorReads).toBe(2);
  });
});
