// @vitest-environment jsdom
import type { ApiResult } from "@hyperchat/api-client";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PAGE, Pager, useList } from "./paging";

type Rows = { rows: string[] };
const ok = (rows: string[]): ApiResult<Rows> => ({ ok: true, status: 200, data: { rows } });
const down = {
  ok: false,
  error: { kind: "network", error: "The API could not be reached" },
} as ApiResult<Rows>;
const rows = (n: number, from: number) => Array.from({ length: n }, (_, i) => `Row ${from + i + 1}`);

const ctx = { admin: "u1", enforcement: "active" as const, recheck: vi.fn() }; // stable, as the shell passes it

/** A list with one filter and Previous/Next, as the admin screens use the shared pieces. */
function List({ read }: { read: (filter: string, offset: number) => ApiResult<Rows> }) {
  const [filter, setFilter] = useState("open");
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, retry } = useList(ctx, async () => read(filter, offset), [filter], offset);
  return (
    <div>
      <button
        onClick={() => {
          setFilter("closed");
          setOffset(0);
        }}
      >
        Closed
      </button>
      {retry}
      <ul>
        {data?.rows.map((r) => (
          <li key={r}>{r}</li>
        ))}
      </ul>
      {data && <Pager offset={shownOffset} count={data.rows.length} onPage={setOffset} />}
    </div>
  );
}
const click = (name: string) =>
  act(async () => {
    fireEvent.click(screen.getByRole("button", { name }));
  });

afterEach(cleanup);

describe("the shared admin pager and list read", () => {
  it("reaches the second page, and offers no Next on the last one", async () => {
    const asked: number[] = [];
    render(
      <List read={(_f, offset) => (asked.push(offset), ok(offset === 0 ? rows(PAGE, 0) : rows(3, PAGE)))} />,
    );
    expect(await screen.findByText("1-50")).toBeTruthy();
    await click("Next");
    expect(await screen.findByText("51-53")).toBeTruthy();
    expect(screen.getByText("Row 52")).toBeTruthy();
    expect(asked).toEqual([0, PAGE]);
    expect((screen.getByRole("button", { name: "Next" }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole("button", { name: "Previous" }) as HTMLButtonElement).disabled).toBe(false);
  });

  it("keeps the rows shown, under their own label, when a page fails to load; the retry reaches it", async () => {
    let failing = true;
    render(
      <List read={(_f, offset) => (offset === 0 ? ok(rows(PAGE, 0)) : failing ? down : ok(rows(3, PAGE)))} />,
    );
    await screen.findByText("1-50");
    await click("Next");
    expect(await screen.findByRole("button", { name: "Try again" })).toBeTruthy();
    expect(screen.getByText("Row 1")).toBeTruthy();
    expect(screen.getByText("1-50")).toBeTruthy();
    expect(screen.queryByText("51-100")).toBeNull();
    failing = false;
    await click("Try again");
    expect(await screen.findByText("51-53")).toBeTruthy();
  });

  it("clears the rows when the filter changes, so a failed read never shows the previous filter's rows", async () => {
    render(<List read={(filter) => (filter === "open" ? ok(["Open row"]) : down)} />);
    expect(await screen.findByText("Open row")).toBeTruthy();
    await click("Closed");
    expect(await screen.findByRole("button", { name: "Try again" })).toBeTruthy();
    expect(screen.queryByText("Open row")).toBeNull();
  });
});
