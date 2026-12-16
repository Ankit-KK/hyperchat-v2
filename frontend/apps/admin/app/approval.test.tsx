// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { useApproval } from "./approval";

afterEach(cleanup);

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
