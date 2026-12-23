// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result> = {};
const ok = (data: unknown): Result => ({ ok: true, status: 200, data });
vi.mock("./creator-api", () => ({
  creatorApi: Object.fromEntries(
    ["obsTokens", "createObsToken", "revealObsLink", "revokeObsToken"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const { ObsLinksView, GRACE_SECONDS, overlayLinks, googleConfirmUrl } = await import("./obs-links");

const creator = { id: "c1", slug: "tsukii", name: "Tsukii" };
const SECRET = "obs_secret_token_value_1234567890";
const token = (over: object = {}) => ({
  id: "t1",
  state: "active",
  created_at: "2026-12-01T10:00:00Z",
  last_used_at: "2026-12-08T09:00:00Z",
  usage_count: 12,
  expires_at: null,
  revoked_at: null,
  can_show: false,
  ...over,
});
const links = {
  token: token({ id: "t2" }),
  previous_tokens_revoking: 1,
  player_url: `https://api.example/obs/player#token=${SECRET}`,
  media_source_url: `https://api.example/api/v1/obs/audio/next?token=${SECRET}`,
};
const names = () => calls.map((c) => c.name);
const writes: string[] = [];

beforeEach(() => {
  calls.length = 0;
  writes.length = 0;
  sessionStorage.clear();
  localStorage.clear();
  answers = {
    obsTokens: () => ok({ tokens: [token()] }),
    createObsToken: () => ok(links),
    revealObsLink: () => ok({ player_url: links.player_url, media_source_url: links.media_source_url }),
    revokeObsToken: () => ok({ token: token({ state: "revoked" }) }),
  };
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: async (text: string) => void writes.push(text) },
  });
});
afterEach(cleanup);

async function open() {
  render(<ObsLinksView creator={creator} />);
  await screen.findByText("In use");
}

describe("OBS links", () => {
  it("lists each link's state and use, never the link itself", async () => {
    await open();
    expect(screen.getByText(/used 12 times/)).toBeTruthy();
    expect(document.body.textContent).not.toContain("token=");
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("asks before replacing the link in use, saying when the old one stops", async () => {
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Make a new link…" }));
    expect(screen.getByText(new RegExp(`stops working ${GRACE_SECONDS} seconds after`))).toBeTruthy();
    expect(names()).not.toContain("createObsToken");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Make a new link" }));
    });
    expect(names()).toContain("createObsToken");
  });

  it("makes the first link without asking", async () => {
    answers.obsTokens = () => ok({ tokens: [] });
    render(<ObsLinksView creator={creator} />);
    await screen.findByText("No OBS link yet.");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Make an OBS link" }));
    });
    expect(names()).toContain("createObsToken");
  });

  it("keeps the new link hidden until asked, copies it, and never stores it or puts it in the page URL", async () => {
    answers.obsTokens = () => ok({ tokens: [] });
    const href = window.location.href;
    render(<ObsLinksView creator={creator} />);
    await screen.findByText("No OBS link yet.");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Make an OBS link" }));
    });
    expect(screen.getByText("Your new OBS link is ready. It will not be shown again.")).toBeTruthy();
    expect(document.body.textContent).not.toContain(SECRET); // hidden
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy browser source link" }));
    });
    expect(writes).toEqual([links.player_url]);
    expect(screen.getByText("Browser Source link copied.")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Show links" }));
    expect(document.body.textContent).toContain(SECRET);
    expect(sessionStorage.length + localStorage.length).toBe(0);
    expect(window.location.href).toBe(href);
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(document.body.textContent).not.toContain(SECRET); // gone with the view's memory
  });

  it("adds the overlay host's three links, from the player URL's fragment only, hidden like the others", async () => {
    vi.stubGlobal("location", {
      origin: "https://dashboard.quicktestspace.site",
      href: "https://dashboard.quicktestspace.site/",
    });
    try {
      answers.obsTokens = () => ok({ tokens: [] });
      render(<ObsLinksView creator={creator} />);
      await screen.findByText("No OBS link yet.");
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Make an OBS link" }));
      });
      expect(screen.getByText("Alerts overlay link")).toBeTruthy();
      expect(document.body.textContent).not.toContain(SECRET);
      await act(async () => {
        fireEvent.click(screen.getByRole("button", { name: "Copy alerts overlay link" }));
      });
      expect(writes).toEqual([`https://overlay.quicktestspace.site/alerts#token=${SECRET}`]);
      expect(overlayLinks(links.player_url).map(([, url]) => url)).toEqual(
        ["alerts", "goal", "leaderboard"].map(
          (v) => `https://overlay.quicktestspace.site/${v}#token=${SECRET}`,
        ),
      );
      expect(overlayLinks(links.media_source_url)).toEqual([]); // never from the Media Source query
      expect(overlayLinks("https://api.example/obs/player#token=bad")).toEqual([]);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("shows the two player links first and keeps the overlays in their own section (FI-3)", async () => {
    vi.stubGlobal("location", { origin: "https://dashboard.quicktestspace.site" });
    answers.createObsToken = () => ok(links);
    answers.obsTokens = () => ok({ tokens: [] });
    render(<ObsLinksView creator={creator} />);
    await screen.findByText("No OBS link yet.");
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Make an OBS link" }));
    });
    const main = within(screen.getByRole("region", { name: "Main links" }));
    expect(main.getAllByRole("button").map((b) => b.textContent)).toEqual([
      "Copy browser source link",
      "Copy media source link",
    ]);
    expect(main.getByText(/does not work in a Browser Source/)).toBeTruthy();
    const extra = within(screen.getByRole("region", { name: "Optional overlays" }));
    expect(extra.getAllByRole("button")).toHaveLength(3);
    expect(document.body.textContent).not.toContain(SECRET); // still hidden until asked
    vi.unstubAllGlobals();
  });

  it("shows no overlay links on a host without an overlay twin", async () => {
    expect(overlayLinks(links.player_url)).toEqual([]); // jsdom's localhost
  });

  it("after a create with no clear answer, reads the list again and says a link may have been made", async () => {
    await open();
    answers.createObsToken = () => ({
      ok: false,
      error: { kind: "network", error: "The API could not be reached" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Make a new link…" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Make a new link" }));
    });
    expect(screen.getByText(/could not confirm the new link/)).toBeTruthy();
    expect(screen.getByText(new RegExp(`stops working within ${GRACE_SECONDS} seconds`))).toBeTruthy();
    expect(names()).toEqual(["obsTokens", "createObsToken", "obsTokens"]); // read again, never retried
  });

  it("shows a plain refusal as the API words it", async () => {
    await open();
    answers.createObsToken = () => ({
      ok: false,
      error: { kind: "http", status: 429, error: "Too many requests", code: "rate_limited" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Make a new link…" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Make a new link" }));
    });
    expect(screen.getByText("Too many requests")).toBeTruthy();
    expect(screen.queryByText(/could not confirm/)).toBeNull();
  });

  it("gets a link again only when asked, hidden first, and forgets it on Done", async () => {
    answers.obsTokens = () => ok({ tokens: [token({ can_show: true })] });
    await open();
    expect(names()).toEqual(["obsTokens"]);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Get this link again" }));
    });
    expect(calls.at(-1)).toEqual({ name: "revealObsLink", args: ["c1", "t1"] });
    expect(document.body.textContent).not.toContain(SECRET);
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Copy browser source link" }));
    });
    expect(writes).toEqual([links.player_url]);
    fireEvent.click(screen.getByRole("button", { name: "Show links" }));
    expect(document.body.textContent).toContain(SECRET);
    expect(sessionStorage.length + localStorage.length).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    expect(document.body.textContent).not.toContain(SECRET);
    expect(names()).not.toContain("createObsToken"); // nothing was replaced
  });

  it("offers no link again when the server says this account cannot, and shows a refusal as worded", async () => {
    await open();
    expect(screen.queryByRole("button", { name: "Get this link again" })).toBeNull();
    cleanup();
    answers.obsTokens = () => ok({ tokens: [token({ can_show: true })] });
    answers.revealObsLink = () => ({
      ok: false,
      error: {
        kind: "http",
        status: 403,
        error: "Sign out and sign in again to see this link",
        code: "sign_in_again",
      },
    });
    await open();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Get this link again" }));
    });
    expect(screen.getByText("Sign out and sign in again to see this link")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Confirm with Google" })).toBeNull();
  });

  it("sends a Google account to a fresh Google sign-in, by a full page link to the API only", async () => {
    answers.obsTokens = () => ok({ tokens: [token({ can_show: true })] });
    answers.revealObsLink = () => ({
      ok: false,
      error: {
        kind: "http",
        status: 403,
        error: "Confirm with a fresh Google sign-in to see this link",
        code: "obs_link_google_confirmation_required",
      },
    });
    const href = window.location.href;
    await open();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Get this link again" }));
    });
    expect(screen.getByText("Confirm with a fresh Google sign-in to see this link")).toBeTruthy();
    const link = screen.getByRole("link", { name: "Confirm with Google" }) as HTMLAnchorElement;
    expect(link.getAttribute("href")).toBe(googleConfirmUrl("c1"));
    expect(new URL(link.href).pathname).toBe("/api/v1/dashboard/streamers/c1/obs-tokens/confirm/google");
    expect(new URL(link.href).search + new URL(link.href).hash).toBe(""); // no secret, no query
    expect(sessionStorage.length + localStorage.length).toBe(0);
    expect(window.location.href).toBe(href);
  });

  it("offers Google again when the confirmation was too old, and says when a transfer stopped a new link", async () => {
    answers.obsTokens = () => ok({ tokens: [token({ can_show: true })] });
    const text = "Sign out of Google, sign in again, then confirm within 5 minutes";
    answers.revealObsLink = () => ({
      ok: false,
      error: { kind: "http", status: 403, error: text, code: "obs_link_auth_time_stale" },
    });
    await open();
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Get this link again" }));
    });
    expect(screen.getByText(text)).toBeTruthy();
    const link = screen.getByRole("link", { name: "Confirm with Google" });
    expect(link.getAttribute("href")).toBe(googleConfirmUrl("c1"));
    const moved = "This creator's owner has changed: no link was made";
    answers.createObsToken = () => ({
      ok: false,
      error: { kind: "http", status: 409, error: moved, code: "creator_owner_changed" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Make a new link…" }));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Make a new link" }));
    });
    expect(screen.getByText(moved)).toBeTruthy();
    expect(screen.queryByText(/could not confirm the new link/)).toBeNull();
  });

  it("revokes a link only after a confirmation", async () => {
    await open();
    const list = within(screen.getByRole("region", { name: "Your links" }));
    fireEvent.click(list.getByRole("button", { name: "Revoke…" }));
    expect(list.getByText(/stops this link at once/)).toBeTruthy();
    expect(names()).not.toContain("revokeObsToken");
    await act(async () => {
      fireEvent.click(list.getByRole("button", { name: "Revoke this link" }));
    });
    expect(calls.find((c) => c.name === "revokeObsToken")!.args).toEqual(["c1", "t1"]);
  });
});
