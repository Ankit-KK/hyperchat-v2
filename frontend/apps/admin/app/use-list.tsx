"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { useEffect, useState } from "react";
import { outcomeOf, readProblem, type Ctx } from "../lib/admin";
import { Retry } from "./applications";

/** One read of the API, again on demand: a signed-out or passkey answer re-checks the session, any other failure is a retry. */
export function useList<T>(ctx: Ctx, read: () => Promise<ApiResult<T>>, deps: unknown[]) {
  const [data, setData] = useState<T | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  useEffect(() => {
    let live = true;
    void read().then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      setFailed(readProblem(r));
      if (r.ok) setData(r.data);
    });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `read` is rebuilt each render; its inputs are `deps`
  }, [ctx, asked, ...deps]);
  const reread = () => setAsked((n) => n + 1);
  return { data, reread, retry: failed && <Retry text={failed} onRetry={reread} /> };
}
