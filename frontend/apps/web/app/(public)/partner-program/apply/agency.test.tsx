// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { isMarketingPath } from "../../../../lib/marketing";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { path: string; body?: unknown; opts?: unknown }[] = [];
let answer: () => Result;
vi.mock("../../../../lib/browser-api", () => ({
  browserApi: {
    post: async (path: string, body?: unknown, opts?: unknown) => {
      calls.push({ path, body, opts });
      return answer();
    },
  },
}));
const { AgencyApplicationForm } = await import("./agency-form");

beforeEach(() => {
  calls.length = 0;
  answer = () => ({
    ok: false,
    error: {
      kind: "http",
      status: 503,
      error: "Agency applications are not open right now. Please try again later.",
      code: "agency_applications_unavailable",
    },
  });
});
afterEach(cleanup);

const type = (label: string, value: string) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("Partner Program application (/partner-program/apply)", () => {
  it("is served by this app, not forwarded to the website", () => {
    expect(isMarketingPath("/partner-program")).toBe(true);
    expect(isMarketingPath("/partner-program/apply")).toBe(false);
  });

  const TERMS = { version: "2026-12", sha256: "a".repeat(64), url: "/partner-program" };
  function fillValid() {
    type("Organization name", " Bright Talent ");
    fireEvent.change(screen.getByLabelText("Organization type"), { target: { value: "talent_manager" } });
    type("Country (2-letter code, e.g. IN)", "in");
    type("Your name", "Asha");
    type("Contact email", "asha@bright.example");
    type(
      "Social links (optional, up to 5, one https:// link per line)",
      "https://x.example/b\n\n https://y.example/b ",
    );
    type("About your organization", "We manage creators.");
  }
  const send = (button: HTMLElement) =>
    act(async () => {
      fireEvent.submit(button.closest("form")!);
    });

  it("while no terms are published, says applications are not open and sends nothing", async () => {
    render(<AgencyApplicationForm terms={null} />);
    expect(screen.getByText("Partner applications are not open yet.")).toBeTruthy();
    const button = screen.getByRole("button", { name: "Send the application" });
    expect(button.matches(":disabled")).toBe(true);
    expect(button.closest("form")!.method).toBe("post");
    fillValid();
    await send(button);
    expect(calls).toEqual([]);
    expect(screen.queryByText(/answers below/)).toBeNull();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("marks each wrong field as it is left, saying what to change", () => {
    render(<AgencyApplicationForm terms={null} />);
    const check = (label: string, value: string, says: RegExp) => {
      const input = screen.getByLabelText(label);
      fireEvent.change(input, { target: { value } });
      fireEvent.blur(input);
      expect(input.getAttribute("aria-invalid")).toBe("true");
      const note = document.getElementById(input.getAttribute("aria-describedby")!)!;
      expect(note.textContent).toMatch(says);
    };
    check("Country (2-letter code, e.g. IN)", "I", /two-letter code/);
    check("Website (optional, https://)", "http://bright.example", /https:\/\//);
    check(
      "Social links (optional, up to 5, one https:// link per line)",
      Array.from({ length: 6 }, (_, i) => `https://s${i}.example`).join("\n"),
      /at most five/,
    );
    check(
      "Social links (optional, up to 5, one https:// link per line)",
      "ftp://x.example",
      /start with https/,
    );
    const country = screen.getByLabelText("Country (2-letter code, e.g. IN)");
    fireEvent.change(country, { target: { value: "IN" } });
    fireEvent.blur(country);
    expect(country.getAttribute("aria-invalid")).toBeNull(); // corrected: no longer marked
  });

  it("once terms are published: refuses a wrong form with focus on the first wrong field, else sends once without cookies", async () => {
    render(<AgencyApplicationForm terms={TERMS} />);
    const button = screen.getByRole("button", { name: "Send the application" });
    await send(button);
    expect(calls).toEqual([]);
    expect(document.activeElement).toBe(screen.getByLabelText("Organization name"));
    fillValid();
    fireEvent.click(screen.getByRole("checkbox"));
    await send(button);
    expect(calls).toEqual([
      {
        path: "/api/v1/public/agency-applications",
        body: {
          organization_name: "Bright Talent",
          organization_type: "talent_manager",
          country_code: "IN",
          representative_name: "Asha",
          contact_email: "asha@bright.example",
          website: null,
          social_links: ["https://x.example/b", "https://y.example/b"],
          description: "We manage creators.",
          terms_version: "2026-12",
          terms_sha256: "a".repeat(64),
          accept_terms: true,
        },
        opts: { credentials: "omit" },
      },
    ]);
    expect(
      await screen.findByText("Agency applications are not open right now. Please try again later."),
    ).toBeTruthy();
  });
});
