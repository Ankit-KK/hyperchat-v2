"use client";

import type { StepUpAction } from "@hyperchat/api-client";
import { Button } from "@hyperchat/ui";
import { useCallback, useRef, useState } from "react";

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
 * The approval step for withStepUp: `approve(action)` shows what will happen and to whom, next to the exact values,
 * and resolves when the administrator approves (then the passkey prompt follows) or cancels.
 */
export function useApproval() {
  const [asked, setAsked] = useState<StepUpAction | null>(null);
  const answer = useRef<((yes: boolean) => void) | null>(null);
  const approve = useCallback(
    (action: StepUpAction) =>
      new Promise<boolean>((resolve) => {
        answer.current = resolve;
        setAsked(action);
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
        Approve with your passkey
      </h3>
      <p>{describe(asked)}</p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 font-mono text-xs">
        <dt className="text-muted-foreground">action</dt>
        <dd className="break-all">{asked.action}</dd>
        <dt className="text-muted-foreground">target</dt>
        <dd className="break-all">{asked.target}</dd>
        {Object.entries(asked.params).map(([key, value]) => (
          <div key={key} className="contents">
            <dt className="text-muted-foreground">{key}</dt>
            <dd className="break-all">{JSON.stringify(value)}</dd>
          </div>
        ))}
      </dl>
      <div className="flex gap-2">
        <Button size="sm" onClick={() => decide(true)}>
          Approve with passkey
        </Button>
        <Button size="sm" variant="secondary" onClick={() => decide(false)}>
          Cancel
        </Button>
      </div>
    </section>
  );
  return { approve, panel };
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
