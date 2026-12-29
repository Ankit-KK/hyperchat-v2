"use client";

import { Alert, Button, Label } from "@hyperchat/ui";
import { useId, useRef, useState, type FormEvent } from "react";
import { paymentLine } from "../lib/payouts";
import { agency, type InvoiceBody } from "../lib/api";
import { major, toMinor } from "../lib/money";
import { Field, Submit, day, message, refusal, text, useRead, type Outcome } from "./ui";

const MAX_BYTES = 5 * 1024 * 1024; // the API's limit (routers/agency_invoices.py MAX_DOCUMENT_BYTES)

/** The API gives at most this many, newest first, and does not say that it left some out. */
const INVOICES_LIMIT = 200;
const STATE: Record<string, string> = {
  submitted: "submitted",
  under_review: "being reviewed",
  approved: "approved as a claim",
  paid: "paid",
  rejected: "rejected",
  invalidated: "invalidated",
};

export async function sha256Hex(bytes: ArrayBuffer): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

type Uploaded = { file: File; document_id: string; sha256: string };

/**
 * GET /agency/invoices (aggregate balances and this agency's invoices) and the submission: the PDF goes straight to
 * the private store through a presigned PUT (POST /invoices/documents), then POST /invoices names it, with an
 * Idempotency-Key kept for the same body so a repeat after an unclear answer answers the first result. Nothing here
 * pays the agency: an approved invoice is a reviewed claim, and a paid one shows the date and reference HyperChat
 * recorded after paying it by hand (0106). Never an identity check or the details HyperChat verified (OD-P9).
 */
export function Invoices({ active, signedOut }: { active: boolean; signedOut: () => void }) {
  const list = useRead(agency.invoices, signedOut);
  const [pending, setPending] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  const uploaded = useRef<Uploaded | null>(null); // reused while the same file is chosen: no second upload
  const attempt = useRef<{ body: string; key: string } | null>(null);
  const fileId = useId();

  async function upload(file: File): Promise<Uploaded | Outcome> {
    if (uploaded.current?.file === file) return uploaded.current;
    if (file.size < 1 || file.size > MAX_BYTES)
      return { tone: "error", text: "Choose one PDF of at most 5 MB." };
    const bytes = await file.arrayBuffer();
    if (new TextDecoder().decode(bytes.slice(0, 5)) !== "%PDF-")
      return { tone: "error", text: "The file is not a PDF." };
    const ticket = await agency.upload(file.size);
    if (!ticket.ok) {
      if (ticket.error.kind === "unauthorized") signedOut();
      return refusal(ticket);
    }
    let put: Response;
    try {
      put = await fetch(ticket.data.upload_url, {
        method: "PUT",
        body: bytes,
        headers: { "content-type": ticket.data.content_type },
        credentials: "omit",
        cache: "no-store",
      });
    } catch {
      return { tone: "error", text: "The PDF could not be uploaded. Try again." };
    }
    if (!put.ok) return { tone: "error", text: "The PDF could not be uploaded. Try again." };
    uploaded.current = { file, document_id: ticket.data.document_id, sha256: await sha256Hex(bytes) };
    return uploaded.current;
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    const file = (formElement.elements.namedItem("document") as HTMLInputElement | null)?.files?.[0];
    const currency = text(form, "currency").toUpperCase();
    const amount = toMinor(text(form, "amount"), currency);
    if (!file || !file.size) return setOutcome({ tone: "error", text: "Choose the invoice PDF." });
    if (!/^[A-Z]{3}$/.test(currency))
      return setOutcome({ tone: "error", text: "Enter a 3-letter currency code." });
    if (amount === null)
      return setOutcome({
        tone: "error",
        text: `Enter the amount in ${currency}, with at most its usual decimals.`,
      });
    setPending(true);
    setOutcome(null);
    try {
      const doc = await upload(file);
      if (!doc || !("document_id" in doc)) return setOutcome(doc);
      const body: InvoiceBody = {
        document_id: doc.document_id,
        document_sha256: doc.sha256,
        currency,
        amount_minor: amount,
        invoice_number: text(form, "invoice_number"),
        invoice_date: text(form, "invoice_date"),
        legal_name: text(form, "legal_name"),
        tax_id: text(form, "tax_id") || null,
        billing_address: text(form, "billing_address"),
      };
      const json = JSON.stringify(body);
      if (attempt.current?.body !== json) attempt.current = { body: json, key: crypto.randomUUID() };
      const result = await agency.submit(body, attempt.current.key);
      list.reload(); // whatever the answer: the list says what happened
      if (result.ok) {
        setOutcome({
          tone: "info",
          text: `Invoice ${body.invoice_number} is submitted for review (${major(amount, currency)} reserved from your balance). It is not a payment.`,
        });
        uploaded.current = null;
        attempt.current = null;
        formElement.reset();
      } else if (result.error.kind === "unauthorized") signedOut();
      else
        setOutcome(
          result.error.kind === "http"
            ? refusal(result)
            : {
                tone: "error",
                text: "No clear answer from HyperChat. Check the list below; sending the same invoice again is safe and answers the first result.",
              },
        );
    } finally {
      setPending(false);
    }
  }

  async function download(id: string) {
    const result = await agency.document(id);
    if (result.ok)
      window.location.assign(result.data.url); // a 60-second signed address of an attachment
    else if (result.error.kind === "unauthorized") signedOut();
    else setOutcome(refusal(result));
  }

  return (
    <div className="space-y-6">
      <Alert>
        Nothing in this portal pays your agency. An invoice reserves the amount from your eligible balance and
        goes to HyperChat for review; an approved invoice is a reviewed claim, not a payment. HyperChat marks
        an invoice paid, with the date and reference, only after it has paid it. Eligible balances stay at
        zero until HyperChat&apos;s reconciliation is built, so every invoice is refused for now.
      </Alert>

      <section className="space-y-2">
        <h2 className="text-lg font-semibold">Balance</h2>
        {list.failed && message(list.failed)}
        {list.data && list.data.balance.length === 0 && (
          <p className="text-sm">No balance yet, and no invoice threshold is set for your agency.</p>
        )}
        <ul className="space-y-1 text-sm">
          {list.data?.balance.map((b) => (
            <li key={b.currency}>
              {b.currency}: available {major(b.available_minor, b.currency)} (eligible{" "}
              {major(b.eligible_minor, b.currency)}, reserved by invoices{" "}
              {major(b.reserved_minor, b.currency)}
              {b.paid_minor ? `, paid ${major(b.paid_minor, b.currency)}` : ""});{" "}
              {b.threshold_minor === null
                ? "no invoice threshold set"
                : `you may invoice once the eligible balance reaches ${major(b.threshold_minor, b.currency)}`}
            </li>
          ))}
        </ul>
      </section>

      {active ? (
        <form method="post" className="max-w-md space-y-3" onSubmit={(e) => void submit(e)}>
          <h2 className="text-lg font-semibold">Submit an invoice</h2>
          <div className="space-y-1">
            <Label htmlFor={fileId}>Invoice PDF (one file, at most 5 MB)</Label>
            <input
              id={fileId}
              name="document"
              type="file"
              accept="application/pdf"
              required
              onChange={() => {
                attempt.current = null;
              }}
            />
          </div>
          <Field
            label="Currency (3 letters)"
            name="currency"
            required
            maxLength={3}
            minLength={3}
            defaultValue="INR"
          />
          <Field label="Amount" name="amount" inputMode="decimal" required />
          <Field label="Invoice number" name="invoice_number" required maxLength={64} />
          <Field label="Invoice date" name="invoice_date" type="date" required />
          <Field label="Legal name" name="legal_name" required maxLength={200} />
          <Field label="Tax id (optional)" name="tax_id" maxLength={64} />
          <Field label="Billing address" name="billing_address" required maxLength={500} />
          <Submit pending={pending}>Upload and submit the invoice</Submit>
        </form>
      ) : (
        <p className="text-sm">Only an active agency can submit invoices.</p>
      )}
      <div aria-live="polite">{message(outcome)}</div>

      <section className="space-y-2">
        <h2 className="text-lg font-semibold">Your invoices</h2>
        {list.data && list.data.invoices.length === 0 && <p className="text-sm">No invoices yet.</p>}
        {list.data && list.data.invoices.length >= INVOICES_LIMIT && (
          <p className="text-sm text-muted-foreground">
            At most your newest {INVOICES_LIMIT} invoices are listed here.
          </p>
        )}
        <ul className="space-y-2 text-sm">
          {list.data?.invoices.map((i) => (
            <li key={i.id} className="rounded-md border border-border p-3">
              <p>
                {i.invoice_number} · {day(i.invoice_date)} · {major(i.amount_minor, i.currency)} ·{" "}
                {STATE[i.state] ?? i.state}
              </p>
              {i.decision_reason && <p>Reason: {i.decision_reason}</p>}
              {i.state === "paid" && i.payment && <p>{paymentLine(i.payment)}</p>}
              {i.document_state === "clean" ? (
                <Button variant="ghost" size="sm" onClick={() => void download(i.id)}>
                  Download the PDF
                </Button>
              ) : (
                <p className="text-muted-foreground">
                  {i.document_state === "rejected"
                    ? "This PDF did not pass HyperChat's check, so it cannot be opened."
                    : "The PDF is checked before anyone can open it."}
                </p>
              )}
              {i.document_state === "rejected" && i.state === "submitted" && (
                <p>
                  HyperChat will reject this invoice. After that you can send a new one, with a new invoice
                  number and a new PDF.
                </p>
              )}
            </li>
          ))}
        </ul>
      </section>
    </div>
  );
}
