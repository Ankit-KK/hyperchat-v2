"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useState } from "react";
import { outcomeOf, readProblem, type Ctx } from "../lib/admin";

/** The admin lists' page size (the routes take limit and offset; 50 is their default). */
export const PAGE = 50;

/** A failed read: what went wrong, and a retry the administrator presses (nothing is retried by itself). */
export function Retry({ text, onRetry }: { text: string; onRetry: () => void }) {
  return (
    <div className="space-y-2">
      <Alert tone="error">{text}</Alert>
      <Button size="sm" variant="secondary" onClick={onRetry}>
        Try again
      </Button>
    </div>
  );
}

/**
 * A list read with the shell's session rules and a retry; `reread` after a change.
 * - `filters`: what the list shows (a state, a search). The rows belong to the filters they were read with: after a
 *   filter change none are shown until the new read answers, so a failed read never leaves the previous filter's
 *   rows under the new one.
 * - `offset`: the page this read asks for. A failed page keeps the rows already shown, and `shownOffset` stays the
 *   offset of those rows, so the pager never labels them as the page that failed to load.
 * - `refresh`: a parent's change counter; a new value reads the same page again (the rows stay until it answers).
 */
export function useList<T>(
  ctx: Ctx,
  read: () => Promise<ApiResult<T>>,
  filters: unknown[] = [],
  offset = 0,
  refresh = 0,
) {
  const key = JSON.stringify(filters);
  const [shown, setShown] = useState<{ key: string; offset: number; data: T } | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  useEffect(() => {
    let live = true;
    void read().then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      setFailed(readProblem(r));
      if (r.ok) setShown({ key, offset, data: r.data });
    });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `read` is rebuilt each render; its inputs are the filters and the offset
  }, [ctx, asked, key, offset, refresh]);
  const reread = () => setAsked((n) => n + 1);
  const current = shown?.key === key ? shown : null;
  return {
    data: current?.data ?? null,
    shownOffset: current?.offset ?? 0,
    reread,
    retry: failed && <Retry text={failed} onRetry={reread} />,
  };
}

/** Previous and Next by PAGE. With a total: "1-50 of 51"; without one, Next is offered whenever a full page came back. */
export function Pager({
  offset,
  count,
  total,
  onPage,
}: {
  /** The offset of the rows shown (useList's shownOffset), never a page that failed to load. */
  offset: number;
  count: number;
  total?: number;
  onPage: (offset: number) => void;
}) {
  const more = total === undefined ? count === PAGE : offset + PAGE < total;
  if (offset === 0 && !more) return null;
  return (
    <div className="flex items-center gap-2 text-sm">
      <Button
        size="sm"
        variant="secondary"
        disabled={offset === 0}
        onClick={() => onPage(Math.max(0, offset - PAGE))}
      >
        Previous
      </Button>
      <span className="text-muted-foreground">
        {count ? `${offset + 1}-${offset + count}` : "none"}
        {total === undefined ? "" : ` of ${total}`}
      </span>
      <Button size="sm" variant="secondary" disabled={!more} onClick={() => onPage(offset + PAGE)}>
        Next
      </Button>
    </div>
  );
}
