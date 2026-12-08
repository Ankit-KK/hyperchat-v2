"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useId, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { plain } from "../../../lib/text";
import { creatorApi, type CreatorRef, type Interaction, type InteractionStats } from "./creator-api";

export const inr = (n: number) =>
  new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 2 }).format(n);
export const money = (n: number, currency: string) => {
  try {
    return new Intl.NumberFormat("en-IN", { style: "currency", currency }).format(n);
  } catch {
    return `${currency} ${n}`;
  }
};
export const when = (iso: string) =>
  new Intl.DateTimeFormat("en-IN", {
    dateStyle: "medium",
    timeStyle: "short",
    timeZone: "Asia/Kolkata",
  }).format(new Date(iso));

/** What the donor sent, in the creator's words (one attachment per interaction, as checkout allows). */
export function kindOf(d: Interaction): string {
  if (d.voice_message_url) return "Voice message";
  if (d.media_url) return d.media_type === "gif" ? "GIF" : "Picture";
  if (d.hypersound_url) return "HyperSound";
  if (d.ai_kind) return d.ai_kind === "sfx" ? "AI sound effect" : "AI music";
  return "Message";
}
/** The flag's words (payments/figures.py REVERSAL_FLAG); amounts come only from the API's reversed_inr and net_inr. */
export const REVERSAL: Record<string, string> = {
  reversed: "Refunded or lost to a dispute",
  dispute_open: "Dispute open",
  under_review: "Under review",
};
export const STATUS: Record<string, string> = {
  approved: "Approved",
  auto_approved: "Approved automatically",
  pending: "Waiting for review",
  rejected: "Rejected",
};
const today = () => new Date(Date.now() + 5.5 * 3_600_000).toISOString().slice(0, 10); // the API's days are IST days

/** Interaction history (newest first, 20 at a time), the totals, and the CSV export. Read only. */
export function Interactions({ creator }: { creator: CreatorRef }) {
  return (
    <div className="space-y-8">
      <Stats creator={creator} />
      <ExportCsv creator={creator} />
      <History creator={creator} />
    </div>
  );
}

function Stats({ creator }: { creator: CreatorRef }) {
  const [stats, setStats] = useState<InteractionStats | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  useEffect(() => {
    let live = true;
    void creatorApi.stats(creator.id).then((r) => live && (r.ok ? setStats(r.data) : setProblem(failure(r))));
    return () => {
      live = false;
    };
  }, [creator.id]);
  if (problem) return <Alert tone={problem.tone}>{problem.text}</Alert>;
  if (!stats) return <p className="text-muted-foreground">Loading totals…</p>;
  const tiles: [string, number, number][] = [
    ["Today", stats.today_revenue_inr, stats.today_reversed_inr],
    ["This month", stats.month_revenue_inr, stats.month_reversed_inr],
    ["All time", stats.total_revenue_inr, stats.total_reversed_inr],
  ];
  return (
    <section aria-labelledby="totals-heading" className="space-y-3">
      <h2 id="totals-heading" className="text-lg font-semibold">
        Totals
      </h2>
      <dl className="grid gap-3 sm:grid-cols-4">
        {tiles.map(([label, net, reversed]) => (
          <div key={label} className="rounded-md border border-border p-4">
            <dt className="text-sm text-muted-foreground">{label}</dt>
            <dd className="text-xl font-semibold">{inr(net)}</dd>
            {reversed > 0 && (
              <dd className="text-xs text-muted-foreground">{inr(reversed)} refunded or lost to disputes</dd>
            )}
          </div>
        ))}
        <div className="rounded-md border border-border p-4">
          <dt className="text-sm text-muted-foreground">Interactions</dt>
          <dd className="text-xl font-semibold">{stats.total_donations}</dd>
        </div>
      </dl>
      <p className="text-xs text-muted-foreground">
        Net of refunds and lost disputes, in INR, over every paid interaction. Days are counted in{" "}
        {stats.timezone}.
      </p>
    </section>
  );
}

function ExportCsv({ creator }: { creator: CreatorRef }) {
  const ids = { from: useId(), to: useId() };
  const [problem, setProblem] = useState<Outcome>(null);
  const [pending, setPending] = useState(false);

  async function onSubmit(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const form = new FormData(event.currentTarget);
    setPending(true);
    setProblem(null);
    const from = String(form.get("from") ?? "");
    const to = String(form.get("to") ?? "");
    const r = await creatorApi.exportCsv(creator.id, from, to);
    setPending(false);
    if (!r.ok) return setProblem({ tone: "error", text: r.error });
    const url = URL.createObjectURL(r.blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${creator.slug}-interactions-${from}-to-${to}.csv`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 60_000); // revoked at once, some browsers cancel the download
  }

  return (
    <section aria-labelledby="export-heading" className="space-y-3">
      <h2 id="export-heading" className="text-lg font-semibold">
        Export
      </h2>
      <form method="post" onSubmit={(e) => void onSubmit(e)} className="flex flex-wrap items-end gap-3">
        <div className="flex flex-col gap-1">
          <label htmlFor={ids.from} className="text-sm font-medium">
            From
          </label>
          <input
            id={ids.from}
            name="from"
            type="date"
            required
            max={today()}
            className="h-10 rounded-md border border-border bg-background px-3"
          />
        </div>
        <div className="flex flex-col gap-1">
          <label htmlFor={ids.to} className="text-sm font-medium">
            To
          </label>
          <input
            id={ids.to}
            name="to"
            type="date"
            required
            defaultValue={today()}
            className="h-10 rounded-md border border-border bg-background px-3"
          />
        </div>
        <Button type="submit" variant="secondary" disabled={pending} aria-busy={pending}>
          {pending ? "Preparing…" : "Download CSV"}
        </Button>
      </form>
      <p className="text-xs text-muted-foreground">Whole days in India time, up to 366 days.</p>
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
    </section>
  );
}

function History({ creator }: { creator: CreatorRef }) {
  const [rows, setRows] = useState<Interaction[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [more, setMore] = useState(false);
  const [loading, setLoading] = useState(true);
  const [problem, setProblem] = useState<Outcome>(null);

  useEffect(() => {
    let live = true;
    void creatorApi.interactions(creator.id, null).then((r) => {
      if (!live) return;
      setLoading(false);
      if (!r.ok) return setProblem(failure(r));
      setRows(r.data.donations);
      setCursor(r.data.next_cursor);
      setMore(r.data.has_more);
    });
    return () => {
      live = false;
    };
  }, [creator.id]);

  async function loadMore() {
    if (loading || !cursor) return;
    setProblem(null); // an earlier failure is not this attempt's
    setLoading(true);
    const r = await creatorApi.interactions(creator.id, cursor);
    setLoading(false);
    if (!r.ok) return setProblem(failure(r));
    setRows((seen) => [...seen, ...r.data.donations]);
    setCursor(r.data.next_cursor);
    setMore(r.data.has_more);
  }

  return (
    <section aria-labelledby="history-heading" className="space-y-3">
      <h2 id="history-heading" className="text-lg font-semibold">
        Interactions
      </h2>
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
      <p className="text-xs text-muted-foreground">
        Approved interactions only. The totals and the export include every paid one.
      </p>
      {!loading && !problem && rows.length === 0 && (
        <p className="text-muted-foreground">No approved interactions yet.</p>
      )}
      {rows.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {rows.map((d) => (
            <li key={d.donation_id} className="space-y-1 px-4 py-3 text-sm">
              <div className="flex flex-wrap items-baseline justify-between gap-2">
                <span className="font-medium">{plain(d.donor_name)}</span>
                <span>
                  {money(d.amount, d.currency)}
                  {d.currency !== "INR" && (
                    <span className="text-muted-foreground"> ({inr(d.amount_inr)})</span>
                  )}
                </span>
              </div>
              <div className="flex flex-wrap gap-x-3 text-xs text-muted-foreground">
                <time dateTime={d.created_at}>{when(d.created_at)}</time>
                <span>{kindOf(d)}</span>
                <span>{STATUS[d.moderation_status] ?? d.moderation_status}</span>
                {d.reversal_flag && (
                  <span className="font-medium text-foreground">{REVERSAL[d.reversal_flag]}</span>
                )}
                {d.ai_blocked && <span>AI prompt blocked</span>}
              </div>
              {d.reversed_inr > 0 && (
                // the API's own figures: a partial refund or a lost dispute is never shown as the whole amount
                <p className="text-xs">
                  {inr(d.reversed_inr)} refunded or lost to a dispute; net {inr(d.net_inr)}
                </p>
              )}
              {d.message && (
                <p className="break-words">
                  {plain(d.message)}
                  {!d.message_visible && (
                    <span className="ml-2 text-xs text-muted-foreground">(hidden on stream)</span>
                  )}
                </p>
              )}
              {d.ai_prompt && (
                <p className="break-words text-muted-foreground">Prompt: {plain(d.ai_prompt)}</p>
              )}
            </li>
          ))}
        </ul>
      )}
      {loading && <p className="text-muted-foreground">Loading interactions…</p>}
      {more && !loading && (
        <Button type="button" variant="secondary" onClick={() => void loadMore()}>
          Load more
        </Button>
      )}
    </section>
  );
}
