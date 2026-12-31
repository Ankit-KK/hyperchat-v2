"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import {
  decimalsOf,
  invoices,
  major,
  outcomeOf,
  partners,
  readProblem,
  transfers,
  type AgencyInvoice,
  type Ctx,
  type Decision,
  type InvoiceBalance,
} from "../lib/admin";
import { when } from "./applications";
import { useGuard } from "./approval";
import { AgencyVerification } from "./agency-verification";
import { PaymentPanel } from "./invoice-payment";
import { useRun } from "./kyc";
import { ClearancePanel, ReportForm, TransferReports, TransferSummary } from "./transfers";
import { Pager, useList } from "./paging";

/**
 * Agency invoices (phase 5h). An approved invoice is a reviewed claim, never a payment. A payment record (0106) says
 * what an administrator paid by hand outside HyperChat: nothing here pays an agency or moves money, and the API refuses
 * the record while agency payments are switched off. The document is an untrusted PDF the agency
 * uploaded: it is downloaded through a 60-second signed address (an attachment), never shown in this page, and only
 * once the scan passed it. Thresholds only control when an agency may submit an invoice.
 */
type Guard = ReturnType<typeof useGuard>["guard"];
const STATES: [string, string][] = [
  ["submitted", "Submitted"],
  ["under_review", "Under review"],
  ["approved", "Approved (not paid)"],
  ["paid", "Paid (recorded by hand)"],
  ["rejected", "Rejected"],
  ["invalidated", "Invalidated"],
  ["all", "All"],
];

export function Invoices({ ctx }: { ctx: Ctx }) {
  const { guard: send, panel, cancel } = useGuard(ctx);
  // counts every use of the guard, at the start and at the end: a clearance answer on screen may then be old
  const [sent, setSent] = useState(0);
  const guard: Guard = async (...args) => {
    setSent((n) => n + 1);
    forget(); // a change sent from anywhere on this page may end what an earlier notice allows
    try {
      return await send(...args);
    } finally {
      setSent((n) => n + 1);
    }
  };
  const [state, setState] = useState("submitted");
  const [offset, setOffset] = useState(0);
  const list = useList(ctx, () => invoices.list(state, offset), [state], offset);
  const negative = useList(ctx, () => invoices.negative(), []);
  const agencies = useList(ctx, () => partners.allAgencies(), []);
  const reports = useList(ctx, () => transfers.exceptions(), []);
  const names = Object.fromEntries((agencies.data?.agencies ?? []).map((a) => [a.id, a.name]));
  const { busy, note, run, forget } = useRun(ctx, () => {
    list.reread();
    negative.reread();
    reports.reread();
  });
  const sid = useId();
  return (
    <section aria-labelledby="invoices-heading" className="space-y-4 text-sm">
      <h2 id="invoices-heading" className="text-lg font-semibold">
        Agency invoices
      </h2>
      <p className="text-xs text-muted-foreground">
        Approving an invoice records a reviewed claim; it never pays the agency. Recording a payment notes one
        you made yourself, outside HyperChat. Nothing on this screen moves money.
      </p>
      {panel}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {negative.retry}
      {negative.data && negative.data.agencies.length > 0 && (
        <Alert tone="error">
          Negative available balance:{" "}
          {negative.data.agencies
            .map((n) => `${names[n.agency_id] ?? n.agency_id} ${major(n.available_minor, n.currency)}`)
            .join(" · ")}
        </Alert>
      )}
      <div className="flex flex-col gap-1">
        <Label htmlFor={sid}>Show</Label>
        <select
          id={sid}
          value={state}
          onChange={(e) => {
            cancel();
            setState(e.target.value);
            setOffset(0);
          }}
          className="h-10 max-w-xs rounded-md border border-border bg-background px-3"
        >
          {STATES.map(([v, l]) => (
            <option key={v} value={v}>
              {l}
            </option>
          ))}
        </select>
      </div>
      {list.retry}
      {list.data && list.data.invoices.length === 0 && (
        <p className="text-muted-foreground">No invoices here.</p>
      )}
      <ul className="space-y-3">
        {list.data?.invoices.map((i) => (
          <InvoiceRow
            key={`${i.id}:${i.state}`}
            invoice={i}
            agency={names[i.agency_id] ?? i.agency_id}
            busy={busy}
            guard={guard}
            sent={sent}
            run={run}
            forget={forget}
            ctx={ctx}
          />
        ))}
      </ul>
      {list.data && (
        <Pager
          offset={list.shownOffset}
          count={list.data.invoices.length}
          total={list.data.total}
          onPage={(o) => {
            cancel();
            setOffset(o);
          }}
        />
      )}
      {reports.retry}
      {reports.data && (
        <TransferReports
          rows={reports.data.exceptions}
          more={reports.data.more}
          numbers={Object.fromEntries((list.data?.invoices ?? []).map((i) => [i.id, i.invoice_number]))}
          ctx={ctx}
          busy={busy}
          guard={guard}
          run={run}
        />
      )}
      <Thresholds ctx={ctx} guard={guard} cancel={cancel} agencies={agencies.data?.agencies ?? []} />
    </section>
  );
}

function InvoiceRow({
  invoice: i,
  agency,
  busy,
  guard,
  sent,
  run,
  forget,
  ctx,
}: {
  invoice: AgencyInvoice;
  agency: string;
  busy: boolean;
  guard: Guard;
  sent: number;
  run: ReturnType<typeof useRun>["run"];
  forget: () => void;
  ctx: Ctx;
}) {
  const rid = useId();
  const [reason, setReason] = useState("");
  const [download, setDownload] = useState<string | null>(null);
  const [reporting, setReporting] = useState(false);
  const who = `${i.invoice_number} of ${agency} (${major(i.amount_minor, i.currency)})`;
  const decide = (action: Decision) => {
    const r = reason.trim() || null;
    if ((action === "reject" || action === "invalidate") && !r) return;
    void run(
      () =>
        guard(
          { action: "agency.invoice.decide", target: `agency-invoice:${i.id}` },
          { action },
          (g) => invoices.decide(i.id, { action, reason: r }, g),
          {
            who,
          },
        ),
      (d) => `Invoice ${i.invoice_number} is now ${d.state.replace(/_/g, " ")}.`,
    );
  };
  async function getDocument() {
    setDownload(null);
    const r = await invoices.document(i.id);
    const o = outcomeOf(r);
    if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
    if (!r.ok) return setDownload(readProblem(r));
    if (!/^https:\/\//.test(r.data.url)) return setDownload("The document address is not usable.");
    window.location.assign(r.data.url); // an attachment: the browser downloads it; this page never renders it
  }
  return (
    <li className="space-y-2 rounded-md border border-border p-3">
      <p>
        <span className="font-medium">{i.invoice_number}</span> · {agency} ·{" "}
        {major(i.amount_minor, i.currency)} · dated {i.invoice_date} · {i.state.replace(/_/g, " ")}
        {i.decision_reason ? ` · ${i.decision_reason}` : ""}
      </p>
      <p className="text-muted-foreground">
        {i.legal_name}
        {i.tax_id ? ` · tax id ${i.tax_id}` : ""} · {i.billing_address}
      </p>
      <p>
        Document: {i.document_state}
        {i.scan ? ` · scan ${i.scan.outcome}` : ""}
      </p>
      {i.scan?.uri && <Alert tone="error">This PDF contains links. Do not follow them.</Alert>}
      {i.document_state === "clean" && (
        <div className="space-y-1">
          <Button size="sm" variant="secondary" onClick={() => void getDocument()}>
            Download the PDF
          </Button>
          <p className="text-xs text-muted-foreground">
            An untrusted file from the agency: it downloads, and is never opened in this page.
          </p>
          {download && <Alert tone="error">{download}</Alert>}
        </div>
      )}
      <div className="flex flex-wrap items-end gap-2">
        {i.state === "submitted" && (
          <Button
            size="sm"
            variant="secondary"
            disabled={busy || i.document_state !== "clean"}
            onClick={() => decide("review")}
          >
            Start the review…
          </Button>
        )}
        {i.state === "under_review" && (
          <Button size="sm" variant="secondary" disabled={busy} onClick={() => decide("approve")}>
            Approve as a claim (not a payment)…
          </Button>
        )}
        {(i.state === "submitted" ||
          i.state === "under_review" ||
          (i.state === "approved" && !i.voided_payment)) && (
          <>
            <div className="flex flex-col gap-1">
              <Label htmlFor={rid}>Reason (required to reject or invalidate)</Label>
              <Input id={rid} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
            </div>
            {i.state !== "approved" ? (
              <Button
                size="sm"
                variant="secondary"
                disabled={busy || !reason.trim()}
                onClick={() => decide("reject")}
              >
                Reject…
              </Button>
            ) : (
              <Button
                size="sm"
                variant="secondary"
                disabled={busy || !reason.trim()}
                onClick={() => decide("invalidate")}
              >
                Invalidate…
              </Button>
            )}
          </>
        )}
      </div>
      {i.state === "approved" && i.voided_payment && (
        <p className="text-xs text-muted-foreground">
          This invoice had a payment, so it cannot be invalidated: a void does not say that the money came
          back.
        </p>
      )}
      <TransferSummary invoice={i} />
      {i.state === "approved" && (
        <ClearancePanel
          invoice={i}
          who={who}
          ctx={ctx}
          busy={busy}
          guard={guard}
          run={run}
          forget={forget}
          sent={sent}
        />
      )}
      <PaymentPanel
        invoice={i}
        who={who}
        busy={busy}
        guard={guard}
        run={run}
        passkey={ctx.enforcement === "active"}
      />
      <details>
        <summary className="cursor-pointer" onClick={() => setReporting(true)}>
          Report a transfer that happened…
        </summary>
        {reporting && (
          <ReportForm
            invoice={{
              id: i.id,
              agency_id: i.agency_id,
              currency: i.currency,
              amount_minor: i.amount_minor,
              number: i.invoice_number,
            }}
            who={who}
            ctx={ctx}
            busy={busy}
            guard={guard}
            run={run}
          />
        )}
      </details>
      {i.state === "submitted" && i.document_state !== "clean" && (
        <p className="text-xs text-muted-foreground">
          The review can start once the document has passed its scan.
        </p>
      )}
    </li>
  );
}

function Thresholds({
  ctx,
  guard,
  cancel,
  agencies,
}: {
  ctx: Ctx;
  guard: Guard;
  cancel: () => void;
  agencies: { id: string; name: string; status: string }[];
}) {
  const [selected, setSelected] = useState("");
  const ids = { agency: useId() };
  const agency = agencies.find((a) => a.id === selected);
  return (
    <section aria-labelledby="thresholds-heading" className="space-y-2">
      <h3 id="thresholds-heading" className="font-semibold">
        Balances and invoice thresholds
      </h3>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.agency}>Agency</Label>
        <select
          id={ids.agency}
          value={selected}
          onChange={(e) => {
            cancel();
            setSelected(e.target.value);
          }}
          className="h-10 max-w-xs rounded-md border border-border bg-background px-3"
        >
          <option value="">Choose an agency</option>
          {agencies.map((a) => (
            <option key={a.id} value={a.id}>
              {a.name}
            </option>
          ))}
        </select>
      </div>
      {agency && <AgencyBalance key={agency.id} agency={agency} ctx={ctx} guard={guard} />}
    </section>
  );
}

function AgencyBalance({
  agency,
  ctx,
  guard,
}: {
  agency: { id: string; name: string; status: string };
  ctx: Ctx;
  guard: Guard;
}) {
  const data = useList<InvoiceBalance>(ctx, () => invoices.balance(agency.id), [agency.id]);
  const { busy, note, run } = useRun(ctx, data.reread);
  const ids = { currency: useId(), amount: useId(), reason: useId() };
  const [currency, setCurrency] = useState("INR");
  const [amount, setAmount] = useState("");
  const [reason, setReason] = useState("");
  return (
    <div className="space-y-2 rounded-md border border-border p-3">
      {data.retry}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {data.data && (
        <>
          {data.data.balance.length === 0 && <p className="text-muted-foreground">No balance yet.</p>}
          {data.data.balance.map((b) => (
            <p key={b.currency}>
              {b.currency}: available {major(b.available_minor, b.currency)} (eligible{" "}
              {major(b.eligible_minor, b.currency)}, reserved by invoices{" "}
              {major(b.reserved_minor, b.currency)}
              {b.paid_minor != null ? `, paid ${major(b.paid_minor, b.currency)}` : ""}) · threshold{" "}
              {b.threshold_minor == null
                ? "none (no invoice can be submitted)"
                : major(b.threshold_minor, b.currency)}
            </p>
          ))}
          <details>
            <summary className="cursor-pointer">Threshold history ({data.data.thresholds.length})</summary>
            <ul className="mt-1 space-y-1">
              {data.data.thresholds.map((t) => (
                <li key={t.id}>
                  {when(t.created_at)} · {t.currency} {major(t.minimum_minor, t.currency)}
                  {t.previous_minor != null ? ` (was ${major(t.previous_minor, t.currency)})` : ""} ·{" "}
                  {t.reason}
                </li>
              ))}
            </ul>
          </details>
        </>
      )}
      <AgencyVerification agency={agency} ctx={ctx} guard={guard} />
      {agency.status !== "closed" && (
        <form
          method="post"
          className="flex flex-wrap items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            const cur = currency.trim().toUpperCase();
            const minor = Math.round(Number(amount) * 10 ** decimalsOf(cur));
            if (
              !/^[A-Z]{3}$/.test(cur) ||
              !Number.isSafeInteger(minor) ||
              minor < 1 ||
              minor > 1e15 ||
              !reason.trim()
            )
              return;
            void run(
              () =>
                guard(
                  { action: "agency.invoice_threshold.set", target: `agency:${agency.id}` },
                  { currency: cur, minimum_minor: minor },
                  (g) =>
                    invoices.setThreshold(
                      agency.id,
                      { currency: cur, minimum_minor: minor, reason: reason.trim() },
                      g,
                    ),
                  { who: `the agency "${agency.name}"` },
                ),
              () => "Threshold recorded.",
            ).then((ok) => ok && (setAmount(""), setReason("")));
          }}
        >
          <div className="flex flex-col gap-1">
            <Label htmlFor={ids.currency}>Currency</Label>
            <Input
              id={ids.currency}
              value={currency}
              maxLength={3}
              onChange={(e) => setCurrency(e.target.value)}
              className="w-20"
            />
          </div>
          <div className="flex flex-col gap-1">
            <Label htmlFor={ids.amount}>Minimum balance to invoice</Label>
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
            <Label htmlFor={ids.reason}>Reason (required)</Label>
            <Input
              id={ids.reason}
              value={reason}
              maxLength={500}
              onChange={(e) => setReason(e.target.value)}
            />
          </div>
          <Button type="submit" size="sm" variant="secondary" disabled={busy || !amount || !reason.trim()}>
            Set the threshold…
          </Button>
        </form>
      )}
    </div>
  );
}
