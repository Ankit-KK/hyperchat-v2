"use client";

import { Alert, Button, Label } from "@hyperchat/ui";
import { useEffect, useId, useState } from "react";
import {
  creators,
  outcomeOf,
  readProblem,
  type AutoActivation,
  type Ctx,
  type OnboardingEntry,
} from "../lib/admin";
import { Retry, when } from "./applications";

/**
 * Onboarding (phase 5c), read only: every creator's checklist (backend app/onboarding/checklist.py) and the automatic
 * activation switch. The API offers no way to change the switch (docs/onboarding.md: only the operator, in the
 * database, with an approval reference), so this view shows its state and never offers one.
 */
const CONDITIONS: Record<string, string> = {
  application_approved: "Application approved",
  invitation_accepted: "Invitation accepted",
  ownership_confirmed: "Account ownership confirmed",
  kyc_approved: "Identity verified",
  pan_policy: "Verified with a PAN card",
  profile_picture: "Profile picture",
  background: "Background image",
  no_restriction: "No restriction",
  razorpay_account: "Payment account ready",
  lifecycle_eligible: "Ready to go live",
};
const PAGE = 50;

export function Onboarding({ ctx }: { ctx: Ctx }) {
  const [status, setStatus] = useState("pending");
  const [blockedBy, setBlockedBy] = useState("");
  const [offset, setOffset] = useState(0);
  const [list, setList] = useState<{ total: number; creators: OnboardingEntry[] } | null>(null);
  const [auto, setAuto] = useState<AutoActivation | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  const ids = { status: useId(), blocked: useId() };

  useEffect(() => {
    let live = true;
    void Promise.all([creators.onboarding(status, blockedBy, offset), creators.autoActivation(0)]).then(
      ([r, a]) => {
        if (!live) return;
        for (const x of [r, a]) {
          const o = outcomeOf(x);
          if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
        }
        setFailed(readProblem(r) ?? readProblem(a));
        if (r.ok) setList(r.data);
        if (a.ok) setAuto(a.data);
      },
    );
    return () => {
      live = false;
    };
  }, [status, blockedBy, offset, asked, ctx]);

  return (
    <section aria-labelledby="onboarding-heading" className="space-y-4">
      <h2 id="onboarding-heading" className="text-lg font-semibold">
        Onboarding
      </h2>
      {failed && <Retry text={failed} onRetry={() => setAsked((n) => n + 1)} />}
      {auto && (
        <section
          aria-labelledby="auto-heading"
          className="space-y-2 rounded-md border border-border p-3 text-sm"
        >
          <h3 id="auto-heading" className="font-semibold">
            Automatic activation: {auto.enabled ? "ON" : "OFF"}
          </h3>
          <p>
            {auto.enabled
              ? "Creators that meet every condition go live without a person activating them."
              : "Every creator is activated by a person."}{" "}
            Only HyperChat&apos;s operator can switch it, with an approval reference; it cannot be changed
            here.
          </p>
          {auto.changed_at && (
            <p className="text-muted-foreground">
              Last changed {when(auto.changed_at)}
              {auto.changed_by ? ` by ${auto.changed_by}` : ""}
              {auto.approval_reference ? ` (approval ${auto.approval_reference})` : ""}.
            </p>
          )}
          {auto.activations.length > 0 && (
            <>
              <p className="font-medium">Recent automatic activations</p>
              <ul className="space-y-1">
                {auto.activations.map((x) => (
                  <li key={`${x.streamer_id}:${x.created_at}`}>
                    /{x.slug} · {when(x.created_at)} · now {x.status}
                    {x.pan_status === "pan_verified" ? " · PAN verified" : " · not PAN verified"}
                    {x.payout_hold ? " · payouts on hold" : ""}
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      )}
      <div className="flex flex-wrap gap-3">
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.status}>Status</Label>
          <select
            id={ids.status}
            value={status}
            onChange={(e) => {
              setStatus(e.target.value);
              setOffset(0);
            }}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            <option value="pending">Pending</option>
            <option value="active">Live</option>
            <option value="">Any</option>
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.blocked}>Blocked by</Label>
          <select
            id={ids.blocked}
            value={blockedBy}
            onChange={(e) => {
              setBlockedBy(e.target.value);
              setOffset(0);
            }}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            <option value="">Anything</option>
            {Object.entries(CONDITIONS).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
      </div>
      {list && list.creators.length === 0 && <p className="text-muted-foreground">No creators here.</p>}
      {list && list.creators.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {list.creators.map((e) => {
            const open = e.conditions.filter((c) => c.blocking);
            return (
              <li key={e.streamer_id} className="space-y-1 px-3 py-2 text-sm">
                <p>
                  <span className="font-medium">/{e.slug}</span>{" "}
                  <span className="text-muted-foreground">
                    {e.status} · {e.track} track ·{" "}
                    {e.ready_for_activation ? "ready to activate" : `${open.length} step(s) left`}
                    {e.qualifies_for_auto_activation ? "" : " · activated by a person only"}
                    {e.invite_delivery?.last_failure
                      ? ` · invitation delivery failed: ${e.invite_delivery.last_failure}`
                      : ""}
                  </span>
                </p>
                {open.length > 0 && (
                  <p className="text-muted-foreground">
                    Waiting for: {open.map((c) => CONDITIONS[c.condition] ?? c.condition).join(", ")}
                  </p>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {list && list.total > PAGE && (
        <div className="flex items-center gap-2 text-sm">
          <Button
            size="sm"
            variant="secondary"
            disabled={offset === 0}
            onClick={() => setOffset((o) => Math.max(0, o - PAGE))}
          >
            Previous
          </Button>
          <span>
            {offset + 1}-{Math.min(offset + PAGE, list.total)} of {list.total}
          </span>
          <Button
            size="sm"
            variant="secondary"
            disabled={offset + PAGE >= list.total}
            onClick={() => setOffset((o) => o + PAGE)}
          >
            Next
          </Button>
        </div>
      )}
      {!list && !failed && <Alert>Loading…</Alert>}
    </section>
  );
}
