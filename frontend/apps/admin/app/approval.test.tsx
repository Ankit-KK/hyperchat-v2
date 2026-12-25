// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { describe as words, useApproval } from "./approval";

afterEach(cleanup);

describe("what an approval says", () => {
  const close = (cause: string) =>
    words({ action: "agency.close", target: "agency:g1", params: { cause } }, 'the agency "Bright Talent"');
  it.each(["agency_request", "admin_decision"])(
    "closing an agency (%s): its people can still sign in and submit invoices",
    (cause) => {
      expect(close(cause)).toMatch(
        /is signed out, but can sign in again to see its balance and submit invoices for what it earned, unless a for-cause hold keeps it locked out/,
      );
      expect(close(cause)).not.toMatch(/cannot sign in/);
    },
  );
  it("closing an agency for cause: its people are locked out", () => {
    expect(close("for_cause")).toMatch(/is signed out and cannot sign in again/);
    expect(close("for_cause")).not.toMatch(/can sign in again|submit invoices/);
  });

  it.each(["agency.application.approve", "agency.application.reject"])(
    "%s: the applicant is told the decision by email, without the reason",
    (action) => {
      const said = words({ action, target: "agency-application:a1", params: {} });
      expect(said).toMatch(/told the decision by email .*without/);
      expect(said).not.toMatch(/no email/i);
    },
  );
  it("only the first activation of a creator emails its owner", () => {
    const said = (action: string) => words({ action, target: "creator:c1", params: {} });
    expect(said("creator.activate")).toMatch(/owner is told by email/);
    expect(said("creator.reactivate")).not.toMatch(/email/);
  });
});

describe("useApproval", () => {
  it("declines an approval that is still open when another one starts, so no caller is left waiting", async () => {
    let approve!: ReturnType<typeof useApproval>["approve"];
    function Host() {
      const a = useApproval();
      approve = a.approve;
      return <>{a.panel}</>;
    }
    render(<Host />);
    let first: Promise<boolean> | undefined;
    act(() => {
      first = approve({ action: "application.reopen", target: "application:a", params: {} });
    });
    act(() => {
      void approve({ action: "application.reopen", target: "application:b", params: {} });
    });
    await expect(first!).resolves.toBe(false);
    expect(screen.getByText("application:b")).toBeTruthy(); // only the newest one is shown
    expect(screen.queryByText("application:a")).toBeNull();
  });
});
