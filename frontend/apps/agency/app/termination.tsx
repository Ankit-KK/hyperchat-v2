"use client";

import { Button, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { agency, type TerminationRequest } from "../lib/api";
import { day, message, refusal, type Outcome } from "./ui";

/**
 * Asking HyperChat to end one partnership (0120, 11.16). A request changes nothing by itself, the creator is not told,
 * and an administrator decides. `latest` is this agency's newest request for the partnership.
 */
export function EndPartnership({
  invitationId,
  who,
  latest,
  onChanged,
  signedOut,
}: {
  invitationId: string;
  who: string;
  latest: TerminationRequest | undefined;
  onChanged: () => void;
  signedOut: () => void;
}) {
  const id = useId();
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState("");
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  const open = latest?.state === "open";

  async function send(
    call: () => ReturnType<typeof agency.withdrawTermination | typeof agency.requestTermination>,
    done: string,
  ) {
    if (pending) return;
    setPending(true);
    setOutcome(null);
    const r = await call();
    setPending(false);
    if (!r.ok && r.error.kind === "unauthorized") return signedOut();
    onChanged(); // whatever the answer: the list says what happened
    if (!r.ok) return setOutcome(refusal(r));
    setAsking(false);
    setReason("");
    setOutcome({ tone: "info", text: done });
  }

  return (
    <div className="space-y-2">
      {open && (
        <p>
          You asked on {day(latest.created_at)} to end this partnership. HyperChat will decide. Until then
          nothing changes.
        </p>
      )}
      {latest?.state === "refused" && (
        <p>
          HyperChat declined your request of {day(latest.created_at)} to end this partnership. It continues
          unchanged.
        </p>
      )}
      {open ? (
        <Button
          size="sm"
          variant="secondary"
          disabled={pending}
          aria-label={`Withdraw the request to end the partnership with ${who}`}
          onClick={() => void send(() => agency.withdrawTermination(latest.id), "Your request is withdrawn.")}
        >
          Withdraw the request
        </Button>
      ) : asking ? (
        <form
          method="post"
          className="space-y-2"
          onSubmit={(e) => {
            e.preventDefault();
            void send(
              () => agency.requestTermination(invitationId, reason.trim() || null),
              "Your request is sent.",
            );
          }}
        >
          <p>
            HyperChat decides whether the partnership ends. The creator is not told about your request, and
            keeps the account and donations either way.
          </p>
          <Label htmlFor={id}>Reason (optional, only HyperChat sees it)</Label>
          <textarea
            id={id}
            value={reason}
            maxLength={500}
            rows={2}
            onChange={(e) => setReason(e.target.value)}
            className="w-full rounded-md border border-border bg-background p-2 text-sm"
          />
          <div className="flex gap-2">
            <Button type="submit" size="sm" disabled={pending} aria-busy={pending}>
              Send the request
            </Button>
            <Button
              type="button"
              size="sm"
              variant="ghost"
              disabled={pending}
              onClick={() => setAsking(false)}
            >
              Cancel
            </Button>
          </div>
        </form>
      ) : (
        <Button
          size="sm"
          variant="secondary"
          aria-label={`Ask to end the partnership with ${who}`}
          onClick={() => setAsking(true)}
        >
          Ask to end the partnership
        </Button>
      )}
      <div aria-live="polite">{message(outcome)}</div>
    </div>
  );
}
