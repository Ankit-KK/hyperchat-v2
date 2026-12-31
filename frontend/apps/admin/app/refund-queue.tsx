"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { major, ops, type Ctx, type RefundRow, type RefundView } from "../lib/admin";
import { amountText, CHECK_BEFORE_REFUND, refundApproval, refundBody, refundStateText } from "../lib/refunds";
import { when } from "./applications";
import { useGuard } from "./approval";
import { useRun } from "./kyc";
import { Pager, useList } from "./paging";

/**
 * The refund queue (backend B5, 0089): duplicate captures on a paid donation intent that are waiting for a refund.
 * This records; it never refunds. An operator makes the refund (Razorpay dashboard) or asks the partner (Stripe) and
 * records it here, with a reason and the provider's reference. The payment then reads "confirmed", not "refunded": a
 * refund counts only once the provider's signed evidence arrives. Recording always takes the administrator's passkey
 * for exactly this payment, amount, reason and reference (0134). The API's own refusal is shown as it is.
 */
const VIEWS: [RefundView, string][] = [
  ["open", "Open (queued, confirmed, partly refunded)"],
  ["queued", "Queued"],
  ["operator_confirmed", "Confirmed, waiting for evidence"],
  ["refund_partial", "Partly refunded"],
  ["refunded", "Refunded"],
  ["resolved", "Resolved"],
  ["all", "All"],
];

export function RefundQueue({ ctx }: { ctx: Ctx }) {
  const { guard, panel, cancel } = useGuard(ctx);
  const [view, setView] = useState<RefundView>("open");
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, reread, retry } = useList(
    ctx,
    () => ops.refundQueue(view, offset),
    [view],
    offset,
  );
  const { busy, note, run } = useRun(ctx, reread);
  const id = useId();
  return (
    <section aria-label="Refunds" className="space-y-3 text-sm">
      <p className="text-muted-foreground">
        Duplicate payments waiting for a refund. Make the refund yourself (Razorpay dashboard) or ask the
        partner (Stripe), then record it here with your passkey. Recording never refunds anything and moves no
        money.
      </p>
      <Alert>{CHECK_BEFORE_REFUND}</Alert>
      {panel}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      <div className="flex flex-col gap-1">
        <Label htmlFor={id}>Show</Label>
        <select
          id={id}
          value={view}
          onChange={(e) => {
            cancel();
            setOffset(0);
            setView(e.target.value as RefundView);
          }}
          className="h-10 max-w-sm rounded-md border border-border bg-background px-3"
        >
          {VIEWS.map(([v, l]) => (
            <option key={v} value={v}>
              {l}
            </option>
          ))}
        </select>
      </div>
      {retry}
      {data && data.refunds.length === 0 && <p className="text-muted-foreground">No refunds here.</p>}
      <ul className="space-y-3">
        {data?.refunds.map((r) => (
          <RefundItem key={`${r.alert_id}:${r.state}`} row={r} busy={busy} guard={guard} run={run} />
        ))}
      </ul>
      {data && <Pager offset={shownOffset} count={data.refunds.length} onPage={setOffset} />}
    </section>
  );
}

type Guard = ReturnType<typeof useGuard>["guard"];

function RefundItem({
  row: r,
  busy,
  guard,
  run,
}: {
  row: RefundRow;
  busy: boolean;
  guard: Guard;
  run: ReturnType<typeof useRun>["run"];
}) {
  const ids = { reason: useId(), reference: useId() };
  const [reason, setReason] = useState("");
  const [reference, setReference] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const amount = amountText(r.captured_paise, r.currency);
  return (
    <li className="space-y-2 rounded-md border border-border p-3">
      <p>
        <span className="font-medium">{r.payment_id}</span> · {r.provider} · {amount} ·{" "}
        {refundStateText(r.state)} · alerted {when(r.alerted_at)}
      </p>
      <p className="text-muted-foreground">
        Account {r.account ?? "not known"} · order {r.order_id ?? "not known"} · donation{" "}
        {r.donation_id ?? "not known"}
      </p>
      {r.evidence_overdue && (
        <Alert tone="error">
          {r.operator_confirmed_at ? "Confirmed" : "Recorded as refunded"} more than 7 days ago and still no
          signed refund evidence from the provider.
        </Alert>
      )}
      {r.refunded_paise != null && r.refunded_paise > 0 && r.currency && (
        <p>
          Refunded so far: {major(r.refunded_paise, r.currency)} of {amount}
        </p>
      )}
      {r.operator_confirmed_at && (
        <p className="text-muted-foreground">
          Confirmed {when(r.operator_confirmed_at)}
          {r.operator_confirmed_by ? ` by ${r.operator_confirmed_by}` : ""} · reference {r.refund_reference}
          {r.operator_reason ? ` · ${r.operator_reason}` : ""}
        </p>
      )}
      {r.resolved_at && (
        <p className="text-muted-foreground">
          Resolved {when(r.resolved_at)} · {r.resolved_reason}
          {r.resolved_refund_id ? ` · ${r.resolved_refund_id}` : ""}
        </p>
      )}
      {r.state === "queued" && (
        <form
          method="post"
          aria-label={`Record the refund of ${r.payment_id}`}
          className="flex flex-wrap items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            const built = refundBody({ reason, reference });
            setProblem(built.ok ? null : built.text);
            if (!built.ok) return;
            const params = refundApproval(r, built.body);
            void run(
              () =>
                guard(
                  { action: "payment.refund.confirm", target: `payment:${r.payment_id}`, params },
                  params,
                  (g) => ops.confirmRefund(r.payment_id, built.body, g),
                  { always: true },
                ),
              () => `Recorded for ${r.payment_id}: confirmed, waiting for the provider's signed evidence.`,
            ).then((ok) => ok && (setReason(""), setReference("")));
          }}
        >
          <div className="flex flex-col gap-1">
            <Label htmlFor={ids.reason}>Reason (required)</Label>
            <Input
              id={ids.reason}
              value={reason}
              maxLength={500}
              onChange={(e) => setReason(e.target.value)}
            />
          </div>
          <div className="flex flex-col gap-1">
            <Label htmlFor={ids.reference}>Refund reference (rfnd_… or re_…)</Label>
            <Input
              id={ids.reference}
              value={reference}
              maxLength={120}
              onChange={(e) => setReference(e.target.value)}
            />
          </div>
          <Button type="submit" size="sm" variant="secondary" disabled={busy}>
            Record the refund…
          </Button>
          {problem && (
            <p role="alert" className="w-full text-sm text-destructive">
              {problem}
            </p>
          )}
        </form>
      )}
    </li>
  );
}
