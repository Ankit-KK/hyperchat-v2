"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { major, outcomeOf, payouts, readProblem, type Ctx, type LedgerExclusion } from "../lib/admin";
import { EXCLUSIONS } from "../lib/ledger";
import {
  OWNER_ONLY_NOTICE,
  SHADOW_NOTICE,
  approvedBy,
  batchState,
  isEnded,
  isManifested,
  manifestMatches,
  mayDecide,
  notApproverNotice,
  pastWindow,
  pastWindowMark,
  pastWindowNotice,
  plainly,
  rejectReason,
  windowOf,
} from "../lib/payouts";
import { when } from "./applications";
import { useGuard } from "./approval";
import { useRun } from "./kyc";
import { useList } from "./paging";

type Guard = ReturnType<typeof useGuard>["guard"];
const LIST_LIMIT = 100; // the API's own cap, newest first, with no paging

/**
 * Payout batches (backend 0090 and 0097): SHADOW only. A batch lists what would be paid; approving or rejecting it
 * (only the owner's recorded account may) and building its manifest are records. Every action here asks for a
 * passkey, even while enforcement is draft (the API requires it). Nothing pays, and the screen says so. The API's
 * export is left out on purpose: a button for it needs its own decision.
 */
export function PayoutBatches({ ctx }: { ctx: Ctx }) {
  const { guard, panel, cancel } = useGuard(ctx);
  const [selected, setSelected] = useState<number | null>(null);
  const list = useList(ctx, () => payouts.list(), []);
  return (
    <section aria-labelledby="payouts-heading" className="space-y-3 text-sm">
      <h2 id="payouts-heading" className="text-lg font-semibold">
        Payout batches (shadow)
      </h2>
      <Alert tone="info">{SHADOW_NOTICE}</Alert>
      <p className="text-muted-foreground">{OWNER_ONLY_NOTICE}</p>
      {panel}
      {list.retry}
      {list.data && list.data.batches.length === 0 && (
        <p className="text-muted-foreground">No batches yet.</p>
      )}
      {list.data && list.data.batches.length >= LIST_LIMIT && (
        <p className="text-muted-foreground">
          Showing the newest {LIST_LIMIT} batches; the API lists no more than that.
        </p>
      )}
      <ul className="divide-y divide-border rounded-md border border-border">
        {list.data?.batches.map((b) => {
          const past = pastWindow(b);
          return (
            <li key={b.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2">
              <span>
                <span className="font-medium">Batch {b.id}</span> · as of {when(b.as_of)} · {b.line_count}{" "}
                lines · {major(b.total_inr_paise, "INR")} · {batchState(b)}
                {past && ` · ${pastWindowMark(past)}`}
              </span>
              <Button
                size="sm"
                variant="secondary"
                aria-label={`Open batch ${b.id}`}
                onClick={() => {
                  cancel();
                  setSelected(selected === b.id ? null : b.id);
                }}
              >
                {selected === b.id ? "Close" : "Open"}
              </Button>
            </li>
          );
        })}
      </ul>
      {selected !== null && (
        <Batch key={selected} id={selected} ctx={ctx} guard={guard} onChanged={list.reread} />
      )}
    </section>
  );
}

function Batch({ id, ctx, guard, onChanged }: { id: number; ctx: Ctx; guard: Guard; onChanged: () => void }) {
  const detail = useList(ctx, () => payouts.get(id), [id]);
  const { busy, note, run } = useRun(ctx, () => {
    detail.reread();
    onChanged();
  });
  const rid = useId();
  const [reason, setReason] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const [download, setDownload] = useState<string | null>(null);
  const b = detail.data?.batch;
  const target = `payout-batch:${id}`;
  const who = `${id} (${b ? `${b.line_count} lines, ${major(b.total_inr_paise, "INR")}` : "…"})`;
  const open = b && !isEnded(b);
  const manifested = !!b && isManifested(b);
  const past = b ? pastWindow(b, detail.data!.events) : null;
  const decides = !!detail.data && mayDecide(detail.data);
  // the API takes one approval per account; another recorded owner account may still have to give its own
  const approvedByMe = !!detail.data && approvedBy(detail.data.events, ctx.admin);

  async function getManifest() {
    setDownload(null);
    const r = await payouts.manifest(id);
    const o = outcomeOf(r);
    if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
    if (!r.ok) return setDownload(readProblem(r));
    if (!(await manifestMatches(r.data.text, b?.manifest_sha256 ?? null)))
      return setDownload(
        "The file does not match the checksum HyperChat recorded for it, so it is not offered.",
      );
    const url = URL.createObjectURL(new Blob([r.data.text], { type: "text/csv" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = `payout-shadow-${id}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  }

  return (
    <section aria-label={`Batch ${id}`} className="space-y-3 rounded-md border border-border p-3">
      {detail.retry}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {b && (
        <>
          <p>
            Batch {b.id} · {batchState(b)} · built {when(b.built_at)} · {b.line_count} lines,{" "}
            {major(b.total_inr_paise, "INR")}
            {b.excluded_count > 0 ? ` · ${b.excluded_count} excluded` : ""}
          </p>
          <p className="break-all text-xs text-muted-foreground">Digest of the lines: {b.line_digest}</p>
          <table className="w-full text-left">
            <caption className="sr-only">Lines of batch {b.id}</caption>
            <thead>
              <tr>
                <th scope="col">Creator</th>
                <th scope="col">Amount</th>
                <th scope="col">Account</th>
                <th scope="col">Excluded</th>
              </tr>
            </thead>
            <tbody>
              {detail.data!.lines.map((l) => (
                <tr key={l.instruction_id}>
                  <td className="break-all">{l.streamer_id}</td>
                  <td>{major(l.amount_inr_paise, "INR")}</td>
                  <td>{l.account_last4 ? `ending ${l.account_last4}` : ""}</td>
                  <td>
                    {l.excluded_reason
                      ? (EXCLUSIONS[l.excluded_reason as LedgerExclusion] ?? l.excluded_reason)
                      : ""}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <details>
            <summary className="cursor-pointer">History ({detail.data!.events.length})</summary>
            <ul className="mt-1 space-y-1">
              {detail.data!.events.map((e, i) => (
                <li key={i}>
                  {when(e.recorded_at)} · {e.event}
                  {e.actor ? ` by ${e.actor}` : ""}
                  {e.reason ? ` · ${e.reason}` : ""}
                </li>
              ))}
            </ul>
            {detail.data!.events.some((e) => e.actor === "another administrator") && (
              <p className="mt-1 text-xs text-muted-foreground">
                With only two administrators, &quot;another administrator&quot; is the other one: this does
                not make anyone anonymous.
              </p>
            )}
          </details>
          {past && <Alert tone="info">{pastWindowNotice(past, when(b.window_ends_at ?? null))}</Alert>}
          {open && !past && b.window_ends_at && (
            <p className="text-muted-foreground">
              The {windowOf(b)} window ends {when(b.window_ends_at)}, by the database. This is information
              only: a rule recorded later can move it, and the database checks it again before it approves,
              builds or exports.
            </p>
          )}
          {open && !decides && <Alert tone="info">{notApproverNotice(detail.data!)}</Alert>}
          {open && (
            <div className="space-y-2">
              <div className="flex flex-wrap items-end gap-2">
                {decides && !manifested && !past && !approvedByMe && (
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={busy}
                    onClick={() =>
                      void run(
                        () =>
                          guard(
                            { action: "payout.batch.approve", target },
                            { digest: b.line_digest },
                            (g) => payouts.approve(id, b.line_digest, g),
                            { who, always: true },
                          ).then(plainly),
                        () => "Approved in shadow: a record only. Nothing was paid.",
                      )
                    }
                  >
                    Approve this batch (shadow, pays nothing)…
                  </Button>
                )}
                {!manifested && !past && b.approvals > 0 && (
                  <Button
                    size="sm"
                    variant="secondary"
                    disabled={busy}
                    onClick={() =>
                      void run(
                        () =>
                          guard(
                            { action: "payout.manifest.export", target },
                            {},
                            (g) => payouts.buildManifest(id, g),
                            { who, always: true },
                          ).then(plainly),
                        (d) =>
                          `Shadow manifest built (checksum ${d.sha256.slice(0, 12)}…). Nothing was sent anywhere.`,
                      )
                    }
                  >
                    Build the shadow manifest…
                  </Button>
                )}
              </div>
              {decides && (
                <form
                  method="post"
                  aria-label={`Reject batch ${id}`}
                  className="flex flex-wrap items-end gap-2"
                  onSubmit={(e) => {
                    e.preventDefault();
                    const built = rejectReason(reason);
                    setProblem(built.ok ? null : built.text);
                    if (!built.ok) return;
                    void run(
                      () =>
                        guard(
                          { action: "payout.batch.reject", target },
                          { reason: built.body },
                          (g) => payouts.reject(id, built.body, g),
                          { who, always: true },
                        ).then(plainly),
                      (d) => `Batch ${id} rejected: ${d.voided} instructions voided. Nothing was paid.`,
                    ).then((ok) => ok && setReason(""));
                  }}
                >
                  <div className="flex flex-col gap-1">
                    <Label htmlFor={rid}>Reason for rejecting (10 to 500 characters)</Label>
                    <Input
                      id={rid}
                      value={reason}
                      maxLength={500}
                      onChange={(e) => setReason(e.target.value)}
                    />
                  </div>
                  <Button type="submit" size="sm" variant="secondary" disabled={busy}>
                    Reject the batch…
                  </Button>
                  {problem && (
                    <p role="alert" className="w-full text-sm text-destructive">
                      {problem}
                    </p>
                  )}
                </form>
              )}
            </div>
          )}
          {b.manifest_sha256 && (
            <div className="space-y-1">
              <Button size="sm" variant="secondary" onClick={() => void getManifest()}>
                Download the shadow manifest (CSV)
              </Button>
              <p className="break-all text-xs text-muted-foreground">
                Checksum {b.manifest_sha256}. A shadow file: its first line says so, and it pays nothing.
              </p>
              {download && <Alert tone="error">{download}</Alert>}
            </div>
          )}
        </>
      )}
    </section>
  );
}
