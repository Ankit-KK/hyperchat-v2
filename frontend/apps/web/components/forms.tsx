"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState, type ComponentProps, type FormEvent, type ReactNode } from "react";
import { safeNext, siblingOrigin } from "../lib/hosts";

/** The frame every auth page shares: one heading, one column. */
export function AuthCard({ title, children }: { title: string; children: ReactNode }) {
  return (
    <main className="mx-auto max-w-md px-4 py-16">
      <h1 className="text-2xl font-semibold">{title}</h1>
      <div className="mt-6 space-y-4">{children}</div>
    </main>
  );
}

/** A labelled input; `name` is the FormData key. */
export function Field({ label, ...props }: { label: string } & ComponentProps<typeof Input>) {
  const id = useId();
  return (
    <div className="space-y-1">
      <Label htmlFor={id}>{label}</Label>
      <Input id={id} {...props} />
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
    <Button type="submit" disabled={pending} aria-busy={pending} className="w-full">
      {children}
    </Button>
  );
}
