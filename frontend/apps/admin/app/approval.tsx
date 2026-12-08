"use client";

import type { ApiResult, StepUpAction } from "@hyperchat/api-client";
import { Button } from "@hyperchat/ui";
import { useCallback, useRef, useState } from "react";
import type { Ctx } from "../lib/admin";
import { adminApi } from "../lib/api";
import { withStepUp, type Expected } from "../lib/stepup";

/** What an approval does, in plain words, from the exact values the passkey will sign (never from the form). */
export function describe({ action, params }: StepUpAction): string {
  const p = params as Record<string, unknown>;
  const s = (key: string) => String(p[key] ?? "");
  switch (action) {
    case "application.approve":
      return `Approve this application and create the creator "${s("name")}" at /${s("slug")} (not live until it is activated), paid into the "${s("razorpay_account")}" payment account, for the applicant ${s("email")}.`;
    case "application.reopen":
      return "Reopen this rejected application, so it can be reviewed again.";
    case "application.invite":
      return "Send the applicant their account invitation; any earlier open invitation link stops working.";
    case "admin.invite":
      return p.role === "admin"
        ? `Invite ${s("email")} as an ADMINISTRATOR, with full administration access.`
        : `Invite ${s("email")} as a ${s("role")}, linked to the creator ${s("streamer_id")}.`;
    default:
      return `Approve "${action}".`;
  }
}

/**
 * The approval step: `approve(action, confirmOnly)` shows what will happen and to whom, next to the exact values, and
 * resolves when the administrator approves (then the passkey prompt follows) or cancels. `confirmOnly`: passkey
 * enforcement is not active yet, so this confirmation alone sends the request (and the text says so).
 */
export function useApproval() {
  const [asked, setAsked] = useState<{ action: StepUpAction; confirmOnly: boolean } | null>(null);
  const answer = useRef<((yes: boolean) => void) | null>(null);
  const approve = useCallback(
    (action: StepUpAction, confirmOnly = false) =>
      new Promise<boolean>((resolve) => {
        answer.current?.(false); // an approval still open elsewhere on the page is declined, never left hanging
        answer.current = resolve;
        setAsked({ action, confirmOnly });
      }),
    [],
  );
  const decide = (yes: boolean) => {
    answer.current?.(yes);
    answer.current = null;
    setAsked(null);
  };
  const panel = asked && (
    <section
      aria-labelledby="approval-heading"
      className="space-y-3 rounded-md border-2 border-primary p-4 text-sm"
    >
      <h3 id="approval-heading" className="text-base font-semibold">
        {asked.confirmOnly ? "Confirm this change" : "Approve with your passkey"}
      </h3>
      <p>{describe(asked.action)}</p>
      {asked.confirmOnly && (
        <p className="text-muted-foreground">
          No passkey is used yet: passkey approval is not switched on, so confirming sends it straight away.
        </p>
      )}
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 font-mono text-xs">
        <dt className="text-muted-foreground">action</dt>
        <dd className="break-all">{asked.action.action}</dd>
        <dt className="text-muted-foreground">target</dt>
        <dd className="break-all">{asked.action.target}</dd>
        {Object.entries(asked.action.params).map(([key, value]) => (
          <div key={key} className="contents">
            <dt className="text-muted-foreground">{key}</dt>
            <dd className="break-all">{JSON.stringify(value)}</dd>
          </div>
        ))}
      </dl>
      <div className="flex gap-2">
        <Button size="sm" onClick={() => decide(true)}>
          {asked.confirmOnly ? "Confirm and send" : "Approve with passkey"}
        </Button>
        <Button size="sm" variant="secondary" onClick={() => decide(false)}>
          Cancel
        </Button>
      </div>
    </section>
  );
  return { approve, panel };
}

const NOT_CONFIRMED = {
  ok: false as const,
  error: {
    kind: "http" as const,
    status: 403,
    error: "The change was not confirmed.",
    code: "not_confirmed",
  },
};

/**
 * A sensitive change. Enforcement "active": withStepUp, whose single approval shows the API's own exact values. Any
 * other state: the API never asks for a passkey, so the same plain-words confirmation is shown first, with the values
 * about to be sent (`preview`), and only a confirmation sends the request (once, no grant).
 */
export function useGuard(ctx: Ctx) {
  const { approve, panel } = useApproval();
  const guard = <T,>(
    expect: Expected & { target: string },
    preview: Record<string, unknown>,
    send: (grant: string | null) => Promise<ApiResult<T>>,
  ): Promise<ApiResult<T>> => {
    if (ctx.enforcement === "active")
      return withStepUp({
        send,
        expect,
        approve: (a) => approve(a),
        api: adminApi,
        admin: ctx.admin,
        credentials: ctx.credentials,
      }) as Promise<ApiResult<T>>;
    return (async () =>
      (await approve({ action: expect.action, target: expect.target, params: preview }, true))
        ? send(null)
        : (NOT_CONFIRMED as ApiResult<T>))();
  };
  return { guard, panel, active: ctx.enforcement === "active" };
}

/** An invitation link: shown once, hidden until asked for, copied without being shown, kept in memory only. */
export function SecretLink({ url, onDone }: { url: string; onDone: () => void }) {
  const [shown, setShown] = useState(false);
  const [copied, setCopied] = useState(false);
  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      setCopied(true);
    } catch {
      setShown(true); // no clipboard: show it so it can be copied by hand
    }
  }
  return (
    <div className="space-y-2 rounded-md border border-border p-3 text-sm">
      <p className="font-medium">Invitation link. It will not be shown again.</p>
      {shown ? (
        <code className="block break-all rounded-md bg-muted p-2 text-xs">{url}</code>
      ) : (
        <p className="text-muted-foreground">Hidden.</p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button size="sm" variant="secondary" onClick={() => void copy()}>
          Copy link
        </Button>
        <Button size="sm" variant="secondary" onClick={() => setShown((s) => !s)}>
          {shown ? "Hide link" : "Show link"}
        </Button>
        <Button size="sm" onClick={onDone}>
          Done
        </Button>
      </div>
      <p aria-live="polite" className="text-xs">
        {copied && "Link copied."}
      </p>
    </div>
  );
}
