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

  it("sends once by POST without cookies, accepting no terms, and shows the API's closed answer", async () => {
    render(<AgencyApplicationForm />);
    const button = screen.getByRole("button", { name: "Send the application" });
    expect(button.closest("form")!.method).toBe("post");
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
    await act(async () => {
      fireEvent.submit(button.closest("form")!);
    });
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
          terms_version: "",
          terms_sha256: "",
          accept_terms: false,
        },
        opts: { credentials: "omit" },
      },
    ]);
    expect(
      screen.getByText("Agency applications are not open right now. Please try again later."),
    ).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });
});
