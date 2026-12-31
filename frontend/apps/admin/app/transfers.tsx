"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useEffect, useId, useState } from "react";
import {
  decimalsOf,
  major,
  outcomeOf,
  partners,
  readProblem,
  transfers,
  type AgencyInvoice,
  type ClearanceCheck,
  type Ctx,
  type TransferException,
  type VerificationEvent,
} from "../lib/admin";
import {
  account,
  AUTHORIZATION,
  CHECK_REASONS,
  endedText,
  FAILED_CHECKS,
  indianText,
  signedDocuments,
  stillValid,
  type EvidenceDocument,
} from "../lib/transfers";
import type { Payee, useGuard } from "./approval";
import type { useRun } from "./kyc";
import { DocumentFields, EvidenceFields, evidenceBody, NO_EVIDENCE } from "./transfer-evidence";

type Guard = ReturnType<typeof useGuard>["guard"];
type Run = ReturnType<typeof useRun>["run"];
type Shared = { ctx: Ctx; busy: boolean; guard: Guard; run: Run };

/** What the list of invoices says about an invoice's clearance and its reported transfer. */
export function TransferSummary({ invoice: i }: { invoice: AgencyInvoice }) {
  const c = i.clearance;
  const x = i.exception;
  return (
    <>
      {i.state === "approved" && c && (
        <p>
          {stillValid(c)
            ? `Cleared by the owner until ${indianText(c.ends_at)}, Indian time`
            : endedText(c.end)}
        </p>
      )}
      {x && (
        <Alert tone="error">
          {x.outcome === null
            ? "Exception: the owner must decide"
            : x.outcome === "confirmed"
              ? "Exception, decided: the transfer was for this invoice"
              : "Exception, decided: the transfer was not for this invoice"}
          {" · "}
          {AUTHORIZATION[x.authorization] ?? x.authorization}
          {x.failed_checks.length > 0 && ` · ${x.failed_checks.map((f) => FAILED_CHECKS[f] ?? f).join("; ")}`}
        </Alert>
      )}
    </>
  );
}

/** The verification the signed values name, only if it can be shown: verified, with a name and a method. */
function usablePayee(events: VerificationEvent[], id: string | null): Payee | null {
  const e = events.find((v) => v.id === id);
  if (!e || e.action !== "verified" || !e.legal_name || !e.payout_method) return null;
  return {
    id: e.id,
    legal_name: e.legal_name,
    payout_method: e.payout_method,
    account_last4: e.account_last4,
    bank_code: e.bank_code,
  };
}
/** The owner's clearance and the last look before the click at the bank. Nothing here moves money. */
export function ClearancePanel({
  invoice: i,
  who,
  ctx,
  busy,
  guard,
  run,
  sent,
  forget,
}: Shared & { invoice: AgencyInvoice; who: string; sent: number; forget: () => void }) {
  const [seen, setSeen] = useState<{ check: ClearanceCheck; payee: Payee | null } | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [over, setOver] = useState(false);
  // anything sent from this page may change the answer: the old one goes
  const [at, setAt] = useState(sent);
  if (at !== sent) {
    setAt(sent);
    setSeen(null);
  }
  const ends = seen?.check.clearance?.ends_at;
  useEffect(() => {
    if (!ends) return;
    // the bank's minute must still fit, as the server counts it
    // the clock is read every second: a single long timer would stop while the PC sleeps
    const timer = setInterval(() => Date.now() >= Date.parse(ends) - 60_000 && setOver(true), 1_000);
    return () => clearInterval(timer);
  }, [ends]);
  async function look() {
    setProblem(null);
    setSeen(null);
    setOver(false);
    const r = await transfers.check(i.id);
    const o = outcomeOf(r);
    if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
    if (!r.ok) return setProblem(readProblem(r));
    let payee: Payee | null = null;
    if (r.data.sign.payee_verification) {
      const v = await partners.verification(i.agency_id);
      if (!v.ok) return setProblem(readProblem(v));
      payee = usablePayee(v.data.events, r.data.sign.payee_verification);
    }
    setSeen({ check: r.data, payee });
  }
  const check = seen?.check;
  const c = check?.clearance;
  return (
    <div className="space-y-1">
      <Button
        size="sm"
        variant="secondary"
        disabled={busy}
        onClick={() => {
          forget(); // the notice of an earlier signing must not stand beside the new answer
          void look();
        }}
      >
        {seen ? "Check again (right before the transfer)" : "Check the clearance…"}
      </Button>
      {problem && <Alert tone="error">{problem}</Alert>}
      {check && (
        <div aria-live="polite" className="space-y-1">
          {check.result === "ok" && !over ? (
            <p>
              The transfer may be made now.{" "}
              <strong>Make it only once. If it was already made, do not make it again: record it.</strong>
            </p>
          ) : check.result === "wait" ? (
            <p>Wait for the next full minute before you make the transfer.</p>
          ) : (
            <p>
              Do not make the transfer.{" "}
              {over && check.result === "ok"
                ? CHECK_REASONS.clearance_expired
                : (CHECK_REASONS[check.result] ?? check.result)}
            </p>
          )}
          <p>
            {check.sign.invoice_number} · agency {check.sign.agency} ·{" "}
            {major(check.sign.amount_minor, check.sign.currency)}
            {seen.payee && ` · ${seen.payee.legal_name}, ${seen.payee.payout_method}, ${account(seen.payee)}`}
          </p>
          {/* under a refusal, a remark and an end time would read as a go-ahead */}
          {c && stillValid(c) && (check.result === "wait" || (check.result === "ok" && !over)) && (
            <p>
              Put this text in the bank&apos;s remark field: {c.bank_remark}. Valid until{" "}
              {indianText(c.valid_until)}, Indian time.
            </p>
          )}
          {!c && !seen.payee && <p>No clearance button: the bank details on record cannot be shown.</p>}
          {!c && seen.payee && (
            <Button
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => {
                const payee = seen.payee!;
                void run(
                  () =>
                    guard(
                      { action: "agency.invoice.clear", target: `agency-invoice:${i.id}` },
                      check.sign,
                      (g) => transfers.clear(i.id, g),
                      { who, always: true, payee },
                    ),
                  (d) =>
                    `Put this text in the bank's remark field: ${d.bank_remark}. Valid until ${indianText(d.valid_until)}, Indian time.`,
                  (d) => d.valid_until,
                ).then(() => void look());
              }}
            >
              Clear one transfer…
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

/** A transfer that happened, with or without a clearance. It changes no paid amount and depends on no switch. */
export function ReportForm({
  invoice,
  corrects,
  who,
  busy,
  guard,
  run,
}: Shared & {
  invoice: { id: string; agency_id: string; currency: string; amount_minor: number; number: string };
  corrects?: string;
  who: string;
}) {
  const ids = { currency: useId(), amount: useId(), day: useId(), reference: useId(), reason: useId() };
  const [currency, setCurrency] = useState(invoice.currency);
  const [amount, setAmount] = useState(String(invoice.amount_minor / 10 ** decimalsOf(invoice.currency)));
  const [paidOn, setPaidOn] = useState("");
  const [reference, setReference] = useState("");
  const [reason, setReason] = useState("");
  const [evidence, setEvidence] = useState(NO_EVIDENCE);
  const [problem, setProblem] = useState<string | null>(null);
  return (
    <form
      method="post"
      aria-label={`Report a transfer for the invoice ${invoice.number}`}
      className="flex flex-wrap items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        const cur = currency.trim().toUpperCase();
        const minor = Math.round(Number(amount) * 10 ** decimalsOf(cur));
        const built = evidenceBody(evidence);
        const text = !/^[A-Z]{3}$/.test(cur)
          ? "Enter the currency (three letters)."
          : !Number.isSafeInteger(minor) || minor < 1
            ? "Enter the amount."
            : !paidOn
              ? "Choose the day of the transfer."
              : !reference.trim()
                ? "Enter the bank's reference (up to 64 characters)."
                : !reason.trim()
                  ? "Give the reason (up to 500 characters)."
                  : built.ok
                    ? null
                    : built.text;
        setProblem(text);
        if (text || !built.ok) return;
        const body = {
          currency: cur,
          amount_minor: minor,
          paid_on: paidOn,
          transferred_at: built.transferred_at,
          reference: reference.trim(),
          reason: reason.trim(),
          documents: built.documents,
          ...(corrects ? { corrects } : {}),
        };
        void run(
          () =>
            guard(
              { action: "agency.transfer.report", target: `agency-invoice:${invoice.id}` },
              {
                ...body,
                corrects: corrects ?? null,
                agency: invoice.agency_id,
                documents: signedDocuments(body.documents),
              },
              (g) => transfers.report(invoice.id, body, g),
              { who, always: true },
            ),
          () => "Transfer reported. The owner is told. No money moved here.",
        );
      }}
    >
      <p className="w-full text-xs text-muted-foreground">
        Report a transfer that happened. This is not a payment record and does not change the paid amount.
      </p>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.currency}>Currency</Label>
        <Input
          id={ids.currency}
          value={currency}
          maxLength={3}
          className="w-20"
          onChange={(e) => setCurrency(e.target.value)}
        />
      </div>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.amount}>Amount</Label>
        <Input
          id={ids.amount}
          type="number"
          min={0}
          step="any"
          value={amount}
          onChange={(e) => setAmount(e.target.value)}
        />
      </div>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.day}>Day of the transfer</Label>
        <Input id={ids.day} type="date" value={paidOn} onChange={(e) => setPaidOn(e.target.value)} />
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
        <Label htmlFor={ids.reason}>Reason (one line)</Label>
        <Input id={ids.reason} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
      </div>
      <EvidenceFields value={evidence} onChange={setEvidence} />
      <Button type="submit" size="sm" variant="secondary" disabled={busy}>
        {corrects ? "Report the correction…" : "Report the transfer…"}
      </Button>
      {problem && (
        <p role="alert" className="w-full text-sm text-destructive">
          {problem}
        </p>
      )}
    </form>
  );
}

function DecisionForm({ row, ctx, busy, guard, run }: Shared & { row: TransferException }) {
  const ids = { outcome: useId(), reason: useId() };
  const [outcome, setOutcome] = useState<"" | "confirmed" | "not_this_invoice">("");
  const [reason, setReason] = useState("");
  const [documents, setDocuments] = useState<EvidenceDocument[]>([]);
  const [cleared, setCleared] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  async function choose(next: "" | "confirmed" | "not_this_invoice") {
    setOutcome(next);
    if (next !== "not_this_invoice") return;
    const r = await transfers.check(row.invoice_id);
    const o = outcomeOf(r);
    if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
    setCleared(r.ok && !!r.data.clearance);
  }
  return (
    <form
      method="post"
      aria-label={`Decide on the report ${row.reference}`}
      className="flex flex-wrap items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        const text = !outcome
          ? "Choose your decision."
          : !reason.trim()
            ? "Give the reason (up to 500 characters)."
            : documents.length === 0
              ? "Choose at least one evidence file."
              : documents.length > 20
                ? "At most 20 files."
                : null;
        setProblem(text);
        if (text || !outcome) return;
        const body = { outcome, reason: reason.trim(), documents };
        void run(
          () =>
            guard(
              { action: "agency.transfer.exception.resolve", target: `agency-transfer-exception:${row.id}` },
              {
                ...body,
                documents: signedDocuments(documents),
                invoice: row.invoice_id,
                agency: row.agency_id,
                amount_minor: row.amount_minor,
                currency: row.currency,
                reference: row.reference,
              },
              (g) => transfers.resolve(row.id, body, g),
              { always: true },
            ),
          () => "Decision recorded. No money moved here.",
        );
      }}
    >
      <p className="w-full text-xs text-muted-foreground">
        Your decision does not make the transfer authorized. The note stays.
      </p>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.outcome}>Your decision</Label>
        <select
          id={ids.outcome}
          value={outcome}
          onChange={(e) => void choose(e.target.value as typeof outcome)}
          className="h-10 rounded-md border border-border bg-background px-3"
        >
          <option value="">Choose</option>
          <option value="confirmed">This transfer was for this invoice</option>
          <option value="not_this_invoice">This transfer was not for this invoice</option>
        </select>
      </div>
      {outcome === "confirmed" && (
        <p className="w-full">If this report blocked the payment record, that block can end.</p>
      )}
      {outcome === "not_this_invoice" && (
        <p className="w-full">
          If the invoice has no open clearance and nothing else blocks it, it can be cleared and paid again.
        </p>
      )}
      {outcome === "not_this_invoice" && cleared && (
        <p className="w-full">
          The clearance of this invoice stays open. Its transfer may still be on its way, so the invoice
          cannot be cleared again yet.{" "}
          <strong>Make it only once. If it was already made, do not make it again: record it.</strong>
        </p>
      )}
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.reason}>Reason (one line)</Label>
        <Input id={ids.reason} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
      </div>
      <DocumentFields documents={documents} onChange={setDocuments} />
      <Button type="submit" size="sm" variant="secondary" disabled={busy}>
        Record the decision…
      </Button>
      {problem && (
        <p role="alert" className="w-full text-sm text-destructive">
          {problem}
        </p>
      )}
    </form>
  );
}

function Report({ row, number, ...shared }: Shared & { row: TransferException; number: string }) {
  const [open, setOpen] = useState<"decide" | "correct" | null>(null);
  const undecided = !row.resolution && !row.corrected_by;
  return (
    <li className="space-y-1 rounded-md border border-border p-3">
      <p>
        <span className="font-medium">{row.reference}</span> · {major(row.amount_minor, row.currency)} ·
        invoice {row.invoice_id} · agency {row.agency_id}
      </p>
      <p>
        {row.paid_on}
        {row.transferred_at === null
          ? " · no time shown by the bank"
          : ` · ${indianText(row.transferred_at)}, Indian time`}{" "}
        · recorded {indianText(row.recorded_at)}
      </p>
      <p>
        {AUTHORIZATION[row.authorization] ?? row.authorization}
        {row.failed_checks.length > 0 &&
          ` · ${row.failed_checks.map((f) => FAILED_CHECKS[f] ?? f).join("; ")}`}
      </p>
      {row.reason && <p>Reason: {row.reason}</p>}
      <p className="break-all text-muted-foreground">
        Evidence:{" "}
        {row.documents.map((d) => `${d.kind} ${d.name} (fingerprint ${d.sha256.slice(0, 12)}…)`).join("; ")}
      </p>
      {row.other_invoice_ids.length > 0 && (
        <p>Same reference on invoice: {row.other_invoice_ids.join(", ")}</p>
      )}
      {row.corrects && <p>Corrects the report {row.corrects}.</p>}
      {row.corrected_by && <p>Corrected by the report {row.corrected_by}.</p>}
      {row.payment_id && <p>Recorded as a payment.</p>}
      {row.resolution && (
        <p>
          Decided:{" "}
          {row.resolution.outcome === "confirmed"
            ? "the transfer was for this invoice"
            : "the transfer was not for this invoice"}
          {row.resolution.reason ? ` · ${row.resolution.reason}` : ""}
        </p>
      )}
      {undecided && (
        <div className="flex gap-2">
          <Button size="sm" variant="secondary" onClick={() => setOpen(open === "decide" ? null : "decide")}>
            Decide…
          </Button>
          <Button
            size="sm"
            variant="secondary"
            onClick={() => setOpen(open === "correct" ? null : "correct")}
          >
            Correct this report…
          </Button>
        </div>
      )}
      {undecided && open === "decide" && <DecisionForm row={row} {...shared} />}
      {undecided && open === "correct" && (
        <ReportForm
          {...shared}
          corrects={row.id}
          who={number}
          invoice={{
            id: row.invoice_id,
            agency_id: row.agency_id,
            currency: row.currency,
            amount_minor: row.amount_minor,
            number,
          }}
        />
      )}
    </li>
  );
}

export function TransferReports({
  rows,
  more,
  numbers,
  ...shared
}: Shared & { rows: TransferException[]; more: boolean; numbers: Record<string, string> }) {
  return (
    <section aria-labelledby="transfers-heading" className="space-y-2">
      <h3 id="transfers-heading" className="font-semibold">
        Reported transfers for the owner to decide
      </h3>
      {rows.length === 0 && <p className="text-muted-foreground">None.</p>}
      {more && <p>There may be more reports than shown.</p>}
      <ul className="space-y-3">
        {rows.map((row) => (
          <Report key={row.id} row={row} number={numbers[row.invoice_id] ?? row.invoice_id} {...shared} />
        ))}
      </ul>
    </section>
  );
}
