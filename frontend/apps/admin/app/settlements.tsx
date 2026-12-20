"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState, type ReactNode } from "react";
import { major, type Ctx } from "../lib/admin";
import {
  fileSha256,
  settlements,
  type ImportQuery,
  type Provider,
  type SyncProvider,
} from "../lib/settlements";
import { when } from "./applications";
import { useGuard } from "./approval";
import { useRun } from "./kyc";
import { useList } from "./paging";

/**
 * Settlements (backend 0094 and 0099), mostly read only: provider sync status, reconciliation, discrepancies, stored
 * reports and bank receipts, each labelled with its provider. Shadow evidence: nothing here pays or changes a balance.
 * What the API does not give (fees, FX rate, payment hold reasons, whether sync is switched on) is said to be missing,
 * never filled in. Both writes keep the API's passkey rule, asked for even while enforcement is draft.
 */
const NAMES: Record<Provider, string> = { razorpay: "Razorpay", stripe: "Stripe" };
type Guard = ReturnType<typeof useGuard>["guard"];
type Run = ReturnType<typeof useRun>["run"];

export function Settlements({ ctx }: { ctx: Ctx }) {
  const { guard, panel } = useGuard(ctx);
  const sync = useList(ctx, () => settlements.sync(), []);
  const { busy, note, run } = useRun(ctx, sync.reread);
  return (
    <section aria-labelledby="settlements-heading" className="space-y-6 text-sm">
      <h2 id="settlements-heading" className="text-lg font-semibold">
        Settlements
      </h2>
      <Alert>
        Not provided by the settlement API, so not shown here: provider fees, the FX rate applied and payment
        hold reasons. FX records and a creator's payout blocks are under Operations, Ledger.
      </Alert>
      {panel}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      <Part title="Sync">
        <p className="text-muted-foreground">
          The API does not say whether the sync unit is switched on. A request is only recorded; it runs when
          the unit picks it up.
        </p>
        {sync.retry && <Alert tone="error">Settlement data is unavailable.</Alert>}
        {sync.retry}
        {sync.data?.providers.map((p) => (
          <SyncCard key={p.provider} state={p} busy={busy} guard={guard} run={run} />
        ))}
        {sync.data && sync.data.providers.length === 0 && (
          <p className="text-muted-foreground">No provider reports a sync state.</p>
        )}
      </Part>
      <Part title="Sync discrepancies">
        {sync.data && sync.data.discrepancies.length === 0 && (
          <p className="text-muted-foreground">No discrepancies recorded.</p>
        )}
        {sync.data && sync.data.discrepancies.length > 0 && (
          <Table
            caption="Sync discrepancies"
            head={["Provider", "Settlement", "Line", "Code", "Reported", "Computed", "Detected"]}
            rows={sync.data.discrepancies.map((d) => [
              String(d.id),
              NAMES[d.provider],
              d.settlement_ref ?? "",
              d.line_ref ?? "",
              d.code,
              d.reported_minor ?? "not given",
              d.computed_minor ?? "not given",
              when(d.detected_at),
            ])}
          />
        )}
        <p className="text-xs text-muted-foreground">
          Reported and computed are minor units; the API gives no currency for a discrepancy.
        </p>
      </Part>
      <Reconciliations ctx={ctx} />
      <Stored ctx={ctx} />
      <Import ctx={ctx} guard={guard} onImported={sync.reread} />
    </section>
  );
}

function Part({ title, children }: { title: string; children: ReactNode }) {
  return (
    <section aria-label={title} className="space-y-2">
      <h3 className="text-base font-semibold">{title}</h3>
      {children}
    </section>
  );
}

/** Each row's first cell is its key, not shown. */
function Table({ caption, head, rows }: { caption: string; head: string[]; rows: (string | number)[][] }) {
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left">
        <caption className="sr-only">{caption}</caption>
        <thead>
          <tr>
            {head.map((h) => (
              <th key={h} scope="col" className="pr-3">
                {h}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(([key, ...cells]) => (
            <tr key={key}>
              {cells.map((c, i) => (
                <td key={head[i]} className="pr-3 align-top">
                  {c}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function SyncCard({
  state: p,
  busy,
  guard,
  run,
}: {
  state: SyncProvider;
  busy: boolean;
  guard: Guard;
  run: Run;
}) {
  const failed = p.last_outcome !== null && p.last_outcome !== "ok" && p.last_outcome !== "success";
  return (
    <section
      aria-label={`${NAMES[p.provider]} sync`}
      className="space-y-1 rounded-md border border-border p-3"
    >
      <p className="font-medium">{NAMES[p.provider]}</p>
      <p>Last successful sync: {p.last_success_at ? when(p.last_success_at) : "none recorded"}</p>
      <p>
        Last run:{" "}
        {p.last_run_at
          ? `${when(p.last_run_at)} · ${p.last_outcome ?? "outcome not given"}`
          : "none recorded"}
      </p>
      {(p.last_error || failed) && (
        <Alert tone="error">The last run failed{p.last_error ? `: ${p.last_error}` : "."}</Alert>
      )}
      {p.stale && <Alert tone="error">The data is stale: no recent successful sync.</Alert>}
      <p>Discrepancies in the last 30 days: {p.discrepancies_30d}</p>
      {p.request_pending ? (
        <p className="text-muted-foreground">A sync is requested and has not been picked up.</p>
      ) : (
        <Button
          size="sm"
          variant="secondary"
          disabled={busy}
          onClick={() =>
            void run(
              () =>
                guard(
                  { action: "ledger.settlement.sync", target: `settlement-sync:${p.provider}` },
                  { provider: p.provider },
                  (g) => settlements.requestSync(p.provider, g),
                  { who: NAMES[p.provider], always: true },
                ),
              (d) =>
                d.result === "already_requested"
                  ? "A sync was already requested."
                  : "Sync requested. It has not run yet.",
            )
          }
        >
          Request a {NAMES[p.provider]} sync…
        </Button>
      )}
    </section>
  );
}

const amount = (minor: number | null, currency: string) =>
  minor == null ? "not given" : major(minor, currency);

function Reconciliations({ ctx }: { ctx: Ctx }) {
  const [openOnly, setOpenOnly] = useState(true);
  const list = useList(ctx, () => settlements.reconciliations(openOnly), [openOnly]);
  return (
    <Part title="Reconciliation">
      <label className="flex items-center gap-2">
        <input type="checkbox" checked={openOnly} onChange={(e) => setOpenOnly(e.target.checked)} />
        Outstanding only
      </label>
      {list.retry}
      {list.data && list.data.reconciliations.length === 0 && (
        <p className="text-muted-foreground">
          {openOnly ? "Nothing outstanding." : "No reconciliations yet."}
        </p>
      )}
      {list.data && list.data.reconciliations.length > 0 && (
        <Table
          caption="Reconciliation per settlement or receipt"
          head={[
            "Provider",
            "Stage",
            "Settlement",
            "Status",
            "Provider net",
            "Bank receipts",
            "Difference",
            "Checked",
          ]}
          rows={list.data.reconciliations.map((r) => [
            `${r.provider}:${r.stage}:${r.settlement_ref}:${r.receipt_id}`,
            NAMES[r.provider],
            r.stage,
            r.settlement_ref ?? `receipt ${r.receipt_id}`,
            r.class.replaceAll("_", " "),
            amount(r.provider_net_minor, r.currency),
            amount(r.receipt_total_minor, r.currency),
            amount(r.diff_minor, r.currency),
            when(r.computed_at),
          ])}
        />
      )}
    </Part>
  );
}

function Stored({ ctx }: { ctx: Ctx }) {
  const batches = useList(ctx, () => settlements.batches(), []);
  const receipts = useList(ctx, () => settlements.receipts(), []);
  return (
    <>
      <Part title="Stored reports">
        {batches.retry}
        {batches.data && batches.data.batches.length === 0 && (
          <p className="text-muted-foreground">No report stored.</p>
        )}
        {batches.data && batches.data.batches.length > 0 && (
          <Table
            caption="Stored settlement reports"
            head={["Provider", "Label", "Rows", "Unit", "Period", "SHA-256", "Stored"]}
            rows={batches.data.batches.map((b) => [
              String(b.id),
              NAMES[b.provider],
              b.label,
              b.rows,
              b.amount_unit,
              b.period_from ? `${when(b.period_from)} to ${when(b.period_to)}` : "not given",
              `${b.sha256.slice(0, 12)}…`,
              when(b.imported_at),
            ])}
          />
        )}
      </Part>
      <Part title="Bank receipts">
        <p className="text-muted-foreground">Recorded by the owner; there is no way to add one here.</p>
        {receipts.retry}
        {receipts.data && receipts.data.receipts.length === 0 && (
          <p className="text-muted-foreground">No receipt recorded.</p>
        )}
        {receipts.data && receipts.data.receipts.length > 0 && (
          <Table
            caption="Bank receipts"
            head={["Provider", "Stage", "Settlement", "Amount", "Received", "Account", "State"]}
            rows={receipts.data.receipts.map((r) => [
              String(r.id),
              NAMES[r.provider],
              r.stage,
              r.settlement_ref ?? "",
              major(r.amount_minor, r.currency),
              r.received_on,
              r.bank_last4 ? `ending ${r.bank_last4}` : "",
              r.current ? "current" : "superseded",
            ])}
          />
        )}
      </Part>
    </>
  );
}

function Import({ ctx, guard, onImported }: { ctx: Ctx; guard: Guard; onImported: () => void }) {
  const ids = { file: useId(), provider: useId(), unit: useId() };
  const [file, setFile] = useState<File | null>(null);
  const [provider, setProvider] = useState<Provider>("razorpay");
  const [unit, setUnit] = useState<ImportQuery["amount_unit"]>("minor");
  const { busy, note, run } = useRun(ctx, onImported);
  const query = () => ({ provider, amount_unit: unit, filename: file!.name.replace(/[/\\]/g, "_") });
  const select = "h-10 rounded-md border border-border bg-background px-3";
  return (
    <Part title="Import a report file">
      <p className="text-muted-foreground">
        The file path is for historical records, checks and recovery. Check it first: a check writes nothing.
      </p>
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      <div className="flex flex-wrap items-end gap-2">
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.file}>Report file (up to 10 MB)</Label>
          <Input
            id={ids.file}
            type="file"
            accept=".csv,text/csv"
            onChange={(e) => setFile(e.target.files?.[0] ?? null)}
          />
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.provider}>Provider</Label>
          <select
            id={ids.provider}
            className={select}
            value={provider}
            onChange={(e) => setProvider(e.target.value as Provider)}
          >
            <option value="razorpay">Razorpay</option>
            <option value="stripe">Stripe</option>
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.unit}>Amounts in the file</Label>
          <select
            id={ids.unit}
            className={select}
            value={unit}
            onChange={(e) => setUnit(e.target.value as ImportQuery["amount_unit"])}
          >
            <option value="minor">Minor units (paise, cents)</option>
            <option value="major">Major units (rupees, dollars)</option>
          </select>
        </div>
        <Button
          size="sm"
          variant="secondary"
          disabled={busy || !file}
          onClick={() =>
            void run(
              () => settlements.importFile(query(), file!, true, null),
              (d) =>
                d.result === "already_imported"
                  ? "This file is already stored."
                  : `Checked: ${d.rows} rows can be read. Nothing was stored.`,
            )
          }
        >
          Check the file
        </Button>
        <Button
          size="sm"
          variant="secondary"
          disabled={busy || !file}
          onClick={() =>
            void run(
              async () => {
                const sha = await fileSha256(file!);
                return guard(
                  { action: "ledger.settlement.import", target: `settlement-file:${sha}` },
                  { sha256: sha },
                  (g) => settlements.importFile(query(), file!, false, g),
                  { who: NAMES[provider], always: true },
                );
              },
              (d) =>
                d.result === "already_imported"
                  ? "This file is already stored; nothing changed."
                  : `Stored: ${d.rows} rows.`,
            )
          }
        >
          Store the file…
        </Button>
      </div>
    </Part>
  );
}
