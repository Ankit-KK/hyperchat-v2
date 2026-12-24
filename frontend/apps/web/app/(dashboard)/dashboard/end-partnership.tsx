"use client";

import { Alert, Button, Label } from "@hyperchat/ui";
import { useEffect, useId, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { creatorApi, type CreatorRef, type TerminationRequest } from "./creator-api";

/**
 * The creator's owner asks HyperChat to end the partnership with the agency (0120). A request changes nothing by
 * itself, the agency is not told, and an administrator decides. A linked account (403 owner_only) sees nothing here.
 */
export function EndPartnership({ creator, day }: { creator: CreatorRef; day: (iso: string) => string }) {
  const id = useId();
  const [latest, setLatest] = useState<TerminationRequest | null | undefined>(undefined); // undefined: not known
  const [asked, setAsked] = useState(0);
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState("");
  const [pending, setPending] = useState(false);
  const [problem, setProblem] = useState<Outcome>(null);
  const [outcome, setOutcome] = useState<Outcome>(null);

  useEffect(() => {
    let live = true;
    void creatorApi.termination(creator.id).then((r) => {
      if (!live) return;
      setProblem(r.ok || (r.error.kind === "http" && r.error.code === "owner_only") ? null : failure(r));
      setLatest(r.ok ? r.data.request : undefined);
    });
    return () => {
      live = false;
    };
  }, [creator.id, asked]);

  async function send(
    call: () => ReturnType<typeof creatorApi.requestTermination | typeof creatorApi.withdrawTermination>,
    done: string,
  ) {
    if (pending) return;
    setPending(true);
    setOutcome(null);
    const r = await call();
    setPending(false);
    setAsked((n) => n + 1); // whatever the answer: the next read says what happened
    if (!r.ok) return setOutcome(failure(r));
    setAsking(false);
    setReason("");
    setOutcome({ tone: "info", text: done });
  }

  const open = latest?.state === "open";
  return (
    <div className="space-y-2 pt-2 text-sm">
      {problem && (
        <>
          <Alert tone={problem.tone}>{problem.text}</Alert>
          <Button size="sm" variant="secondary" onClick={() => setAsked((n) => n + 1)}>
            Try again
          </Button>
        </>
      )}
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
      {latest === undefined ? null : open ? (
        <Button
          size="sm"
          variant="secondary"
          disabled={pending}
          onClick={() =>
            void send(() => creatorApi.withdrawTermination(creator.id), "Your request is withdrawn.")
          }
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
              () => creatorApi.requestTermination(creator.id, reason.trim() || null),
              "Your request is sent.",
            );
          }}
        >
          <p>
            HyperChat decides whether the partnership ends. Your agency is not told about your request. You
            keep your account, page and donations either way.
          </p>
          <Label htmlFor={id}>Reason (optional, only HyperChat sees it)</Label>
          <textarea
            id={id}
            value={reason}
            maxLength={500}
            rows={2}
            onChange={(e) => setReason(e.target.value)}
            className="w-full rounded-md border border-border bg-background p-2"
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
        <Button size="sm" variant="secondary" onClick={() => setAsking(true)}>
          Ask to end the partnership
        </Button>
      )}
      <div aria-live="polite">{outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}</div>
    </div>
  );
}
