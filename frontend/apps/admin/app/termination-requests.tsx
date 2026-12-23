"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { terminationRequests, type Ctx, type TerminationRequest } from "../lib/admin";
import { when } from "./applications";
import type { useGuard } from "./approval";
import { useRun } from "./kyc";
import { Pager, useList } from "./paging";

/**
 * Requests to end an agency partnership (0120), from the agency or from the creator. Approving one IS the partnership's
 * end: the same passkey action as ending it by hand, with the cause the request implies.
 */
const STATES: [string, string][] = [
  ["open", "Waiting for a decision"],
  ["approved", "Approved"],
  ["refused", "Refused"],
  ["withdrawn", "Withdrawn"],
  ["closed", "Closed: the partnership ended another way"],
  ["all", "All"],
];
const SIDE = { agency: "The agency asked", creator: "The creator asked" };
type Guard = ReturnType<typeof useGuard>["guard"];

export function TerminationRequests({ ctx, guard, cancel }: { ctx: Ctx; guard: Guard; cancel: () => void }) {
  const id = useId();
  const [state, setState] = useState("open");
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, reread, retry } = useList(
    ctx,
    () => terminationRequests.list(state, offset),
    [state],
    offset,
  );
  const { busy, note, run } = useRun(ctx, reread);
  const decide = (r: TerminationRequest, decision: "approve" | "refuse", text: string) => {
    const who = `of "${r.agency_name}" with ${r.applicant_name}`;
    return decision === "approve"
      ? run(
          () =>
            guard(
              { action: "agency.affiliation.terminate", target: `agency-affiliation:${r.affiliation_id}` },
              { cause: `${r.side}_request` },
              (g) => terminationRequests.approve(r.id, text, g),
              { who },
            ),
          () => "Approved: the partnership has ended.",
        )
      : run(
          () =>
            guard(
              { action: "agency.termination_request.refuse", target: `agency-termination-request:${r.id}` },
              {},
              (g) => terminationRequests.refuse(r.id, text, g),
              { who },
            ),
          () => "Refused: the partnership continues.",
        );
  };
  return (
    <section aria-label="Requests to end a partnership" className="space-y-3 text-sm">
      <div className="flex flex-col gap-1">
        <Label htmlFor={id}>Show</Label>
        <select
          id={id}
          value={state}
          onChange={(e) => {
            cancel();
            setState(e.target.value);
            setOffset(0);
          }}
          className="h-10 max-w-sm rounded-md border border-border bg-background px-3"
        >
          {STATES.map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </div>
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {retry}
      {data && <Pager offset={shownOffset} count={data.requests.length} onPage={setOffset} />}
      {data && data.requests.length === 0 && <p className="text-muted-foreground">No requests here.</p>}
      <ul className="space-y-3">
        {data?.requests.map((r) => (
          <Row key={r.id} request={r} busy={busy} onDecide={(d, text) => void decide(r, d, text)} />
        ))}
      </ul>
    </section>
  );
}

function Row({
  request: r,
  busy,
  onDecide,
}: {
  request: TerminationRequest;
  busy: boolean;
  onDecide: (decision: "approve" | "refuse", note: string) => void;
}) {
  const id = useId();
  const [note, setNote] = useState("");
  const pair = `${r.agency_name} with ${r.applicant_name}`;
  return (
    <li className="space-y-2 rounded-md border border-border p-3">
      <p>
        <span className="font-medium">{r.agency_name}</span> with {r.applicant_name} · {SIDE[r.side]} on{" "}
        {when(r.created_at)}
      </p>
      <p className="text-muted-foreground">
        Request {r.state}
        {r.closed_at ? ` on ${when(r.closed_at)}` : ""} · partnership{" "}
        {r.affiliation_state.replaceAll("_", " ")}
      </p>
      <p className="whitespace-pre-wrap">Reason given: {r.reason ?? "none"}</p>
      {r.decision_note && <p>Decision note: {r.decision_note}</p>}
      {r.state === "open" && (
        <div className="flex flex-wrap items-end gap-2">
          <div className="flex flex-col gap-1">
            <Label htmlFor={id}>Note (required, only administrators see it)</Label>
            <Input id={id} value={note} maxLength={500} onChange={(e) => setNote(e.target.value)} />
          </div>
          <Button
            size="sm"
            variant="destructive"
            disabled={busy || !note.trim()}
            aria-label={`End the partnership of ${pair}`}
            onClick={() => onDecide("approve", note.trim())}
          >
            End the partnership…
          </Button>
          <Button
            size="sm"
            variant="secondary"
            disabled={busy || !note.trim()}
            aria-label={`Refuse the request about ${pair}`}
            onClick={() => onDecide("refuse", note.trim())}
          >
            Refuse the request…
          </Button>
        </div>
      )}
    </li>
  );
}
