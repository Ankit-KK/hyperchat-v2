"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useEffect, useId, useState, type ComponentProps, type ReactNode } from "react";
import { SmokeyBackground } from "./smokey-background";

/**
 * The sign-in and invitation frame: the website's signup design, as on the creator account pages (apps/web AuthCard,
 * PR #323): copper smoke on charcoal and one ivory card. The form works before, and without, the background.
 */
export function AuthFrame({ title, children }: { title: ReactNode; children: ReactNode }) {
  return (
    <main className="hc-auth">
      <SmokeyBackground />
      <div className="hc-auth-card hc-surface-ivory">
        <p className="hc-eyebrow">HyperChat / Partner portal</p>
        <h1 className="hc-auth-title">{title}</h1>
        <div className="mt-8 space-y-6">{children}</div>
      </div>
    </main>
  );
}

/** A labelled input; `name` is the FormData key. The blank placeholder lets the card float the label (CSS). */
export function Field({ label, ...props }: { label: string } & ComponentProps<typeof Input>) {
  const id = useId();
  return (
    <div className="hc-field space-y-1">
      <Label htmlFor={id}>{label}</Label>
      <Input id={id} placeholder=" " {...props} />
    </div>
  );
}

export function Submit({ pending, children }: { pending: boolean; children: ReactNode }) {
  return (
    <Button type="submit" disabled={pending} aria-busy={pending} className="hc-submit">
      {children}
      {/* The website's arrow, drawn inline; shown on the card only. */}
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

export type Outcome = { tone: "info" | "error"; text: ReactNode } | null;

export const message = (outcome: Outcome) => outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>;

/**
 * The API's own sentence for a refusal (its agency messages are written for people), or a fixed one when there was no
 * clear answer: a write may or may not have happened, so the caller re-reads before anything is sent again.
 */
export function refusal(result: ApiResult<unknown>): Outcome {
  if (result.ok) return null;
  const { error } = result;
  if (error.kind === "http" || error.kind === "unauthorized") return { tone: "error", text: error.error };
  return {
    tone: "error",
    text: "No clear answer from HyperChat. Check the list below before you try again.",
  };
}

/**
 * One read, again on reload(): the data, or what went wrong. A 401 hands over to `signedOut` (the session ended).
 */
export function useRead<T>(load: () => Promise<ApiResult<T>>, signedOut: () => void) {
  const [data, setData] = useState<T | null>(null);
  const [failed, setFailed] = useState<Outcome>(null);
  const [asked, setAsked] = useState(0);
  useEffect(() => {
    let live = true;
    void load().then((result) => {
      if (!live) return;
      if (result.ok) {
        setData(result.data);
        setFailed(null);
      } else if (result.error.kind === "unauthorized") signedOut();
      else setFailed({ tone: "error", text: "Could not be loaded. Try again." });
    });
    return () => {
      live = false;
    };
  }, [load, signedOut, asked]);
  return { data, failed, reload: () => setAsked((n) => n + 1) };
}

export const text = (form: FormData, name: string) => String(form.get(name) ?? "").trim();

export const day = (iso: string) => iso.slice(0, 10);
