"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState, type ComponentProps, type FormEvent, type ReactNode } from "react";
import { safeNext, siblingOrigin } from "../lib/hosts";
import { SmokeyBackground } from "./smokey-background";

/**
 * The frame every account page shares, from the website's signup design (hyperchat-frontend
 * src/components/ui/login-form.tsx and login-form.css at 57a072f119): copper smoke on charcoal, one ivory card with an
 * eyebrow line and a display heading. The card carries its own light tokens (packages/ui tokens.css .hc-surface-ivory),
 * so Alert, Button, Input and links follow; fields get the underlined floating-label style there only (globals.css).
 * The form is usable before, and without, the background.
 */
export function AuthCard({
  title,
  eyebrow = "HyperChat",
  children,
}: {
  title: ReactNode;
  eyebrow?: string;
  children: ReactNode;
}) {
  return (
    <main className="hc-auth">
      <SmokeyBackground />
      <div className="hc-auth-card hc-surface-ivory">
        <p className="hc-eyebrow">{eyebrow}</p>
        <h1 className="hc-auth-title">{title}</h1>
        <div className="mt-8 space-y-6">{children}</div>
      </div>
    </main>
  );
}

/**
 * A labelled input; `name` is the FormData key. The blank placeholder lets the auth card float the label above a
 * filled field (CSS :placeholder-shown); elsewhere it shows nothing.
 */
export function Field({ label, ...props }: { label: string } & ComponentProps<typeof Input>) {
  const id = useId();
  return (
    <div className="hc-field space-y-1">
      <Label htmlFor={id}>{label}</Label>
      <Input id={id} placeholder=" " {...props} />
    </div>
  );
}

/** A file input whose button looks like the secondary Button (the native one is plain text on the dark theme). */
export const FILE_INPUT =
  "block w-full text-sm text-muted-foreground file:mr-3 file:h-8 file:cursor-pointer file:rounded-md file:border " +
  "file:border-border file:bg-background file:px-3 file:text-sm file:font-medium file:text-foreground " +
  "hover:file:bg-muted";

export type Outcome = { tone: "info" | "error"; text: ReactNode } | null;

/**
 * Form state for one API call: submits once at a time (a second click while pending does nothing) and never retries.
 * `run` returns the outcome to show; it may also navigate away.
 */
export function useSubmit(run: (form: FormData) => Promise<Outcome>) {
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    setPending(true);
    setOutcome(null);
    try {
      setOutcome(await run(new FormData(event.currentTarget)));
    } finally {
      setPending(false);
    }
  }
  const message = outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>;
  return { pending, onSubmit, message };
}

/** The API's own sentence for a failed call (auth messages are written for users), or a generic one. */
export function failure(result: ApiResult<unknown>): Outcome {
  if (result.ok) return null;
  const { error } = result;
  return {
    tone: "error",
    text:
      error.kind === "http" || error.kind === "unauthorized"
        ? error.error
        : "The service could not be reached. Please try again.",
  };
}

export const text = (form: FormData, name: string) => String(form.get(name) ?? "");

/** After sign-in: the dashboard host, at the page the visitor came from. False on a host with no dashboard twin. */
export function goToDashboard(next: string | null | undefined): boolean {
  const origin = siblingOrigin(window.location.origin, "dashboard");
  if (!origin) return false;
  window.location.assign(origin + safeNext(next));
  return true;
}

export function SubmitButton({ pending, children }: { pending: boolean; children: ReactNode }) {
  return (
    <Button type="submit" disabled={pending} aria-busy={pending} className="hc-submit w-full">
      {children}
      {/* The website's arrow (lucide ArrowRight, drawn inline); shown on the auth card only. */}
      <svg
        className="hc-arrow"
        viewBox="0 0 24 24"
        width="17"
        height="17"
        aria-hidden="true"
        focusable="false"
      >
        <path
          d="M5 12h14M12 5l7 7-7 7"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
        />
      </svg>
    </Button>
  );
}
