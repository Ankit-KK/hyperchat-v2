// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The television draws on canvases jsdom does not have: a stand-in with a link like the real one's pyramid.
vi.mock("./phosphor-crt-404", () => ({
  default: ({ paused }: { paused?: boolean }) => (
    <section aria-hidden="true" data-testid="set" data-paused={paused ? "yes" : "no"}>
      <canvas data-testid="tv" />
      {/* eslint-disable-next-line @next/next/no-html-link-for-pages -- a stand-in for the television's own plain link */}
      <a href="/" tabIndex={-1}>
        TAKE ME HOME
      </a>
    </section>
  ),
}));
let host = "localhost";
vi.mock("next/headers", () => ({ headers: async () => new Map([["host", host]]) }));

const { OffAir } = await import("./off-air");
const { default: NotFound } = await import("../../app/not-found");
// The public host's 404 for unknown creators and unknown paths alike (no not-found file in the creator segment).
const CreatorNotFound = async () => {
  host = "localhost:3000";
  return NotFound();
};

// prefers-reduced-motion, which jsdom does not have.
let reduce = false;
beforeEach(() => {
  reduce = false;
  window.matchMedia = ((query: string) => ({
    matches: reduce && query.includes("reduce"),
    addEventListener: () => {},
    removeEventListener: () => {},
  })) as unknown as typeof window.matchMedia;
});
afterEach(cleanup);
const loaded = () => screen.findByTestId("set"); // the television loads after mount, as its own chunk

describe("the off-air page (F4)", () => {
  it("has one heading, the text and both links as plain HTML; the television is hidden decoration", async () => {
    const { container } = render(await CreatorNotFound());
    expect(screen.getAllByRole("heading", { level: 1 }).map((h) => h.textContent)).toEqual([
      "Stream not found",
    ]);
    expect(screen.getByText(/This channel is off air/)).toBeTruthy();
    const nav = screen.getByRole("navigation", { name: "Elsewhere on HyperChat" });
    expect([...nav.querySelectorAll("a")].map((a) => [a.textContent, a.getAttribute("href")])).toEqual([
      ["Back to home", "/"],
      ["Need a hand?", "/support"],
    ]);
    await loaded();
    await screen.findByRole("button", { name: "Pause animation" });
    expect(screen.getByTestId("tv").closest("[aria-hidden=true]")).not.toBeNull();
    // Nothing in the hidden part takes focus; what is reachable: the two links, then the pause button.
    const focusable = [...container.querySelectorAll("a, button")].filter(
      (e) => e.getAttribute("tabindex") !== "-1",
    );
    expect(focusable.map((e) => e.textContent)).toEqual(["Back to home", "Need a hand?", "Pause animation"]);
    expect(focusable.some((e) => e.closest("[aria-hidden=true]"))).toBe(false);
    const { violations } = await axe.run(container);
    expect(violations).toEqual([]);
  });

  it("draws no television before it has loaded (no JavaScript: the text stands alone)", () => {
    render(<OffAir title="Page not found" text="Nothing here." messages={["PAGE NOT FOUND"]} />);
    expect(screen.queryByTestId("tv")).toBeNull(); // synchronously, before the effect's import
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Page not found");
  });

  it("pauses and plays the television with a real button", async () => {
    render(await CreatorNotFound());
    await loaded();
    expect(screen.getByTestId("set").dataset.paused).toBe("no");
    fireEvent.click(await screen.findByRole("button", { name: "Pause animation" }));
    expect(screen.getByTestId("set").dataset.paused).toBe("yes");
    fireEvent.click(screen.getByRole("button", { name: "Play animation" }));
    expect(screen.getByTestId("set").dataset.paused).toBe("no");
    expect(screen.getByRole("button", { name: "Pause animation" })).toBeTruthy();
  });

  it("has no pause button with reduced motion (the set is already still)", async () => {
    reduce = true;
    render(await CreatorNotFound());
    await loaded();
    await act(async () => {}); // the motion setting has been read
    expect(screen.getByTestId("set")).toBeTruthy();
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("has no pause button in the server HTML (without JavaScript)", async () => {
    const html = renderToStaticMarkup(await CreatorNotFound());
    expect(html).toContain("Stream not found");
    expect(html).not.toMatch(/<button|animation/i);
  });

  it("says the same for every missing creator and never names one", async () => {
    const { container } = render(await CreatorNotFound());
    expect(container.textContent).not.toMatch(/inactive|suspended|pending|banned/i);
  });
});

describe("the root not-found page", () => {
  it("is the off-air page on the public host (unknown creators and paths alike)", async () => {
    host = "localhost:3000";
    render(await NotFound());
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Stream not found");
    expect(screen.getByRole("navigation", { name: "Elsewhere on HyperChat" })).toBeTruthy();
  });

  it.each(["dashboard.localhost:3000", "auth.localhost:3000", "overlay.localhost:3000"])(
    "stays the plain page on %s",
    async (h) => {
      host = h;
      render(await NotFound());
      expect(screen.getByText("There is nothing at this address.")).toBeTruthy();
      expect(screen.queryByRole("navigation", { name: "Elsewhere on HyperChat" })).toBeNull();
    },
  );
});

describe("the notice", () => {
  it("names the 404 television's author and source with its MIT licence", () => {
    const notices = readFileSync(join(__dirname, "../../THIRD-PARTY-NOTICES.md"), "utf8");
    expect(notices).toMatch(/Kedhareswer Naidu/);
    expect(notices).toMatch(/21st\.dev\/@kedhareswer\/components\/phosphor-crt-404/);
    expect(notices).toMatch(/MIT License/);
  });
});
