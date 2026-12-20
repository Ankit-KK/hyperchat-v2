"use client";

import { Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { invoices, type AgencyInvoice } from "../lib/admin";
import { PAYMENT_METHODS, paymentBody } from "../lib/funds";
import type { useGuard } from "./approval";
import type { useRun } from "./kyc";

type Guard = ReturnType<typeof useGuard>["guard"];
type Run = ReturnType<typeof useRun>["run"];

/**
 * Agency payment records (backend 0106): what an administrator paid by hand, outside HyperChat. Recording moves no
 * money and calls no payment provider; the API refuses it (with its own sentence, shown in the note above the list)
 * while payments are switched off, and for an unverified, held or closed agency. One full payment per invoice.
 * After a void the next record must be a correction of the voided one. Only the void's answer names it: no read
 * does, so after a reload the API's own correction_required sentence is all this screen can show.
 */
export function PaymentPanel({
  invoice: i,
  who,
  busy,
  guard,
  run,
  voided,
  onVoided,
}: Props & { voided: string | undefined; onVoided: (paymentId: string) => void }) {
  if (i.state === "approved")
    return <RecordPayment invoice={i} who={who} busy={busy} guard={guard} run={run} voided={voided} />;
  if (i.state === "paid")
    return <PaidInvoice invoice={i} who={who} busy={busy} guard={guard} run={run} onVoided={onVoided} />;
  return null;
}

type Props = { invoice: AgencyInvoice; who: string; busy: boolean; guard: Guard; run: Run };

function RecordPayment({
  invoice: i,
  who,
  busy,
  guard,
  run,
  voided,
}: Props & { voided: string | undefined }) {
  const ids = { date: useId(), method: useId(), reference: useId(), note: useId(), why: useId() };
  const [why, setWhy] = useState("");
  const [paidOn, setPaidOn] = useState("");
  const [method, setMethod] = useState("bank_transfer");
  const [reference, setReference] = useState("");
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  return (
    <form
      method="post"
      aria-label={`Record a payment of the invoice ${i.invoice_number}`}
      className="flex flex-wrap items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        const built = paymentBody({ paid_on: paidOn, method, reference, note });
        setProblem(built.ok ? null : built.text);
        if (!built.ok) return;
        if (voided && !why.trim()) return setProblem("Give the reason for the correction.");
        void run(
          () => {
            const { method: by, reference: ref } = built.body;
            const target = `agency-invoice:${i.id}`;
            if (!voided)
              return guard(
                { action: "agency.invoice.pay", target },
                { method: by, reference: ref },
                (g) => invoices.pay(i.id, built.body, g),
                { who },
              );
            return guard(
              { action: "agency.invoice.payment.correct", target },
              { method: by, reference: ref, corrects: voided },
              (g) =>
                invoices.correctPayment(
                  i.id,
                  { ...built.body, corrects_payment_id: voided, correction_reason: why.trim() },
                  g,
                ),
              { who },
            );
          },
          () => `Payment recorded: ${i.invoice_number} is now paid. No money moved here.`,
        ).then((ok) => ok && (setReference(""), setNote("")));
      }}
    >
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.date}>Paid on</Label>
        <Input id={ids.date} type="date" value={paidOn} onChange={(e) => setPaidOn(e.target.value)} />
      </div>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.method}>Paid by</Label>
        <select
          id={ids.method}
          value={method}
          onChange={(e) => setMethod(e.target.value)}
          className="h-10 rounded-md border border-border bg-background px-3"
        >
          {PAYMENT_METHODS.map(([v, l]) => (
            <option key={v} value={v}>
              {l}
            </option>
          ))}
        </select>
      </div>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.reference}>Bank reference</Label>
        <Input
          id={ids.reference}
          value={reference}
          maxLength={64}
          onChange={(e) => setReference(e.target.value)}
        />
      </div>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.note}>Note (optional)</Label>
        <Input id={ids.note} value={note} maxLength={500} onChange={(e) => setNote(e.target.value)} />
      </div>
      {voided && (
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.why}>Reason for the correction (required)</Label>
          <Input id={ids.why} value={why} maxLength={500} onChange={(e) => setWhy(e.target.value)} />
        </div>
      )}
      <Button type="submit" size="sm" variant="secondary" disabled={busy}>
        {voided ? "Record the correction…" : "Record the payment…"}
      </Button>
      {problem && (
        <p role="alert" className="w-full text-sm text-destructive">
          {problem}
        </p>
      )}
      <p className="w-full text-xs text-muted-foreground">
        Records a payment you made outside HyperChat, in full. It moves no money.
      </p>
    </form>
  );
}

function PaidInvoice({
  invoice: i,
  who,
  busy,
  guard,
  run,
  onVoided,
}: Props & { onVoided: (paymentId: string) => void }) {
  const rid = useId();
  const [reason, setReason] = useState("");
  const p = i.payment;
  return (
    <div className="space-y-2">
      <p>
        {p
          ? `Paid on ${p.paid_on} by ${p.method.replace(/_/g, " ")} · reference ${p.reference}`
          : "Paid (the payment record is not shown)."}
      </p>
      <form
        method="post"
        aria-label={`Void the payment of the invoice ${i.invoice_number}`}
        className="flex flex-wrap items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          const why = reason.trim();
          if (!why) return;
          void run(
            () =>
              guard(
                { action: "agency.invoice.payment.void", target: `agency-invoice:${i.id}` },
                { action: "void" },
                async (g) => {
                  const r = await invoices.voidPayment(i.id, { reason: why }, g);
                  if (r.ok) onVoided(r.data.payment_id);
                  return r;
                },
                { who },
              ),
            () => `Payment voided: ${i.invoice_number} is approved again.`,
          ).then((ok) => ok && setReason(""));
        }}
      >
        <div className="flex flex-col gap-1">
          <Label htmlFor={rid}>Reason for voiding (required)</Label>
          <Input id={rid} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
        </div>
        <Button type="submit" size="sm" variant="secondary" disabled={busy || !reason.trim()}>
          Void the payment…
        </Button>
      </form>
    </div>
  );
}
