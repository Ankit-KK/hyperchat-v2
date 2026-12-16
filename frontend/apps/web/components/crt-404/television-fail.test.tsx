// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

// The television's chunk fails to load (a network error, a blocked file).
vi.mock("./television-set", () => {
  throw new Error("chunk failed");
});
const { OffAir } = await import("./off-air");
afterEach(cleanup);

it("keeps the text and the links, shows no error and no pause button when the television fails to load", async () => {
  render(<OffAir title="Stream not found" text="This channel is off air." messages={["SIGNAL LOST"]} />);
  await act(async () => {});
  await act(async () => {});
  expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Stream not found");
  expect(screen.getByRole("link", { name: "Back to home" })).toBeTruthy();
  expect(screen.queryByRole("button")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
});
