"use client";

import { Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { invoices, type AgencyInvoice } from "../lib/admin";
import { PAYMENT_METHODS, paymentBody } from "../lib/funds";
import { indianSeconds, signedDocuments } from "../lib/transfers";
import type { useGuard } from "./approval";
import type { useRun } from "./kyc";
import { EvidenceFields, evidenceBody, NO_EVIDENCE } from "./transfer-evidence";

type Guard = ReturnType<typeof useGuard>["guard"];
type Run = ReturnType<typeof useRun>["run"];

/**
 * Agency payment records (backend 0106): what an administrator paid by hand, outside HyperChat. Recording moves no
 * money and calls no payment provider; the API refuses it (with its own sentence, shown in the note above the list)
 * while payments are switched off, and for an unverified, held or closed agency. One full payment per invoice.
 * After a void the next record must be a correction of the voided one, which the list names (`voided_payment`): then
 * only the correction is offered, never the plain record. `run` reads the list again after any refusal, so an
 * invoice voided or corrected in another tab switches to the right form.
 */
export function PaymentPanel({ invoice: i, who, busy, guard, run, passkey }: Props) {
  if (i.state === "approved")
    return (
      <RecordPayment
        key={i.voided_payment?.id ?? "plain"}
        invoice={i}
        who={who}
        busy={busy}
        guard={guard}
        run={run}
        passkey={passkey}
      />
    );
  if (i.state === "paid") return <PaidInvoice invoice={i} who={who} busy={busy} guard={guard} run={run} />;
  return null;
}

type Props = { invoice: AgencyInvoice; who: string; busy: boolean; guard: Guard; run: Run; passkey: boolean };

/**
 * Will the database record this payment as an exception? Only a signed record with a time inside the owner's clearance
 * and no voided payment is not one; other conditions are the server's and are not known here.
 */
function exceptionExpected(i: AgencyInvoice, passkey: boolean, noTime: boolean, time: string): boolean {
  const c = i.clearance;
  if (!c || !passkey || i.voided_payment || noTime) return true;
  const at = indianSeconds(time);
  if (at === null) return false; // nothing typed yet
  return at * 1000 < Date.parse(c.valid_from) || (at + 60) * 1000 > Date.parse(c.ends_at);
}

function RecordPayment({ invoice: i, who, busy, guard, run, passkey }: Props) {
  const voided = i.voided_payment ?? null;
  const ids = { date: useId(), method: useId(), reference: useId(), note: useId(), why: useId() };
  const [why, setWhy] = useState("");
  const [paidOn, setPaidOn] = useState("");
  const [method, setMethod] = useState(voided?.method ?? "bank_transfer");
  const [reference, setReference] = useState(voided?.reference ?? "");
  const [note, setNote] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [evidence, setEvidence] = useState(NO_EVIDENCE);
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
        const proof = evidenceBody(evidence);
        if (!proof.ok) return setProblem(proof.text);
        const body = { ...built.body, transferred_at: proof.transferred_at, documents: proof.documents };
        const signed = {
          method: body.method,
          reference: body.reference,
          paid_on: body.paid_on,
          transferred_at: body.transferred_at,
          documents: signedDocuments(body.documents),
        };
        void run(
          () => {
            const target = `agency-invoice:${i.id}`;
            if (!voided)
              return guard(
                { action: "agency.invoice.pay", target },
                signed,
                (g) => invoices.pay(i.id, body, g),
                { who },
              );
            return guard(
              { action: "agency.invoice.payment.correct", target },
              { ...signed, corrects: voided.id },
              (g) =>
                invoices.correctPayment(
                  i.id,
                  { ...body, corrects_payment_id: voided.id, correction_reason: why.trim() },
                  g,
                ),
              { who },
            );
          },
          () => `Payment recorded: ${i.invoice_number} is now paid. No money moved here.`,
        ).then((ok) => ok && setNote(""));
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
      <EvidenceFields value={evidence} onChange={setEvidence} />
      {exceptionExpected(i, passkey, evidence.noTime, evidence.time) && (
        <p className="w-full text-sm">
          This transfer will be recorded as an exception, and the owner is told at once.
        </p>
      )}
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

function PaidInvoice({ invoice: i, who, busy, guard, run }: Omit<Props, "passkey">) {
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
                (g) => invoices.voidPayment(i.id, { reason: why }, g),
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
