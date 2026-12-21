"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import { creators, ledger, major, type Ctx, type LedgerKind } from "../lib/admin";
import {
  BALANCE_BASIS,
  EXCLUSIONS,
  KINDS,
  LEDGER_NOTICE,
  blockText,
  kindText,
  rangeProblem,
} from "../lib/ledger";
import { when } from "./applications";
import { Pager, useList } from "./paging";

/**
 * The shadow ledger (backend 0093): a creator's ledger balance before payout blocks and exclusions, what would still
 * stop its payout, the totals, the entries (by creator, kind and date) and
 * the provisional FX records. Read only; the API says mode "shadow" and so does this screen. Amounts are INR paise
 * as the ledger holds them; a payment's own currency is shown beside it.
 */
export function Ledger({ ctx }: { ctx: Ctx }) {
  const [view, setView] = useState<"summary" | "entries" | "fx">("summary");
  return (
    <section aria-label="Ledger" className="space-y-3 text-sm">
      <Alert tone="info">{LEDGER_NOTICE}</Alert>
      <div className="flex flex-wrap gap-2" role="group" aria-label="Ledger views">
        {(
          [
            ["summary", "Creator balance"],
            ["entries", "Entries"],
            ["fx", "FX records"],
          ] as const
        ).map(([key, label]) => (
          <Button
            key={key}
            size="sm"
            variant={view === key ? "primary" : "secondary"}
            aria-pressed={view === key}
            onClick={() => setView(key)}
          >
            {label}
          </Button>
        ))}
      </div>
      {view === "summary" && <Summary ctx={ctx} />}
      {view === "entries" && <Entries ctx={ctx} />}
      {view === "fx" && <Fx ctx={ctx} />}
    </section>
  );
}

/** A creator select over the first page of the creators list, filtered by a search the administrator submits. */
function CreatorPick({
  ctx,
  value,
  onChange,
  optional,
}: {
  ctx: Ctx;
  value: string;
  onChange: (id: string) => void;
  optional?: boolean;
}) {
  const ids = { q: useId(), pick: useId() };
  const [q, setQ] = useState("");
  const [asked, setAsked] = useState("");
  const list = useList(ctx, () => creators.list(asked, "", 0), [asked]);
  return (
    <div className="flex flex-wrap items-end gap-2">
      <form
        method="post"
        className="flex items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          setAsked(q.trim());
        }}
      >
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.q}>Find a creator</Label>
          <Input id={ids.q} value={q} maxLength={100} onChange={(e) => setQ(e.target.value)} />
        </div>
        <Button type="submit" size="sm" variant="secondary">
          Search
        </Button>
      </form>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.pick}>Creator</Label>
        <select
          id={ids.pick}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          className="h-10 rounded-md border border-border bg-background px-3"
        >
          <option value="">{optional ? "Every creator" : "Choose a creator"}</option>
          {list.data?.creators.map((c) => (
            <option key={c.id} value={c.id}>
              {c.name} (/{c.slug})
            </option>
          ))}
        </select>
      </div>
      {list.retry}
    </div>
  );
}

const inr = (paise: number) => major(paise, "INR");

function Summary({ ctx }: { ctx: Ctx }) {
  const [streamer, setStreamer] = useState("");
  return (
    <div className="space-y-3">
      <CreatorPick ctx={ctx} value={streamer} onChange={setStreamer} />
      {streamer && <SummaryOf key={streamer} ctx={ctx} streamer={streamer} />}
    </div>
  );
}

function SummaryOf({ ctx, streamer }: { ctx: Ctx; streamer: string }) {
  const data = useList(ctx, () => ledger.summary(streamer), [streamer]);
  const s = data.data;
  return (
    <div className="space-y-3">
      {data.retry}
      {s && (
        <div className="space-y-3">
          <p>
            {BALANCE_BASIS}, as of {when(s.as_of)}:{" "}
            <span className="font-medium">{inr(s.balance_inr_paise)}</span> (not paid). Eligible{" "}
            {inr(s.eligible_net_inr_paise)}, reserved {inr(s.reserved_inr_paise)}, adjustments{" "}
            {inr(s.adjustments_inr_paise)}, already instructed {inr(s.instructed_before_inr_paise)}, held{" "}
            {inr(s.held_inr_paise)}, platform retained {inr(s.retained_platform_inr_paise)}, waived{" "}
            {inr(s.waived_inr_paise)}.
          </p>
          {s.excluded_reason && (
            <Alert tone="info">
              A payout batch would exclude this creator: {EXCLUSIONS[s.excluded_reason]}. Only the first
              reason that applies is shown.
            </Alert>
          )}
          {s.payout_gate.every((g) => !g.ok) && (
            <Alert tone="info">
              No payout batch can close now: the payout gate is closed for every provider (
              {s.payout_gate
                .map((g) => `${g.provider}: ${g.reasons.join(", ").replace(/_/g, " ")}`)
                .join("; ")}
              ).
            </Alert>
          )}
          {s.payout_blocks.length === 0 ? (
            <p>No payout block in force.</p>
          ) : (
            <div>
              <p>Payout blocks in force (a payout waits until each one clears):</p>
              <ul className="list-disc pl-5">
                {s.payout_blocks.map((b) => (
                  <li key={`${b.scope}:${b.reason}`}>{blockText(b)}</li>
                ))}
              </ul>
            </div>
          )}
          {s.unsettled_fx > 0 && (
            <Alert tone="info">
              {s.unsettled_fx} provisional FX record{s.unsettled_fx === 1 ? "" : "s"} not yet settled: their
              payouts stay blocked until settlement explains them.
            </Alert>
          )}
          {s.totals.length === 0 ? (
            <p className="text-muted-foreground">No ledger entries yet.</p>
          ) : (
            <table className="w-full text-left">
              <caption className="sr-only">Ledger totals of the creator by kind</caption>
              <thead>
                <tr>
                  <th scope="col">Kind</th>
                  <th scope="col">Component</th>
                  <th scope="col">Entries</th>
                  <th scope="col">Amount</th>
                </tr>
              </thead>
              <tbody>
                {s.totals.map((t) => (
                  <tr key={`${t.entry_kind}:${t.component}`}>
                    <td>{kindText(t.entry_kind)}</td>
                    <td>{t.component}</td>
                    <td>{t.entries}</td>
                    <td>{inr(t.amount_inr_paise)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </div>
  );
}

function Entries({ ctx }: { ctx: Ctx }) {
  const ids = { kind: useId(), from: useId(), to: useId() };
  const [streamer, setStreamer] = useState("");
  const [kind, setKind] = useState<LedgerKind | "">("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [offset, setOffset] = useState(0);
  const problem = rangeProblem(from, to);
  const filters = { streamer, kind, from, to };
  return (
    <div className="space-y-3">
      <CreatorPick
        ctx={ctx}
        value={streamer}
        optional
        onChange={(id) => {
          setOffset(0);
          setStreamer(id);
        }}
      />
      <div className="flex flex-wrap items-end gap-2">
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.kind}>Kind</Label>
          <select
            id={ids.kind}
            value={kind}
            onChange={(e) => {
              setOffset(0);
              setKind(e.target.value as LedgerKind | "");
            }}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            {KINDS.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.from}>From (UTC date)</Label>
          <Input
            id={ids.from}
            type="date"
            value={from}
            onChange={(e) => {
              setOffset(0);
              setFrom(e.target.value);
            }}
          />
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.to}>To (UTC date)</Label>
          <Input
            id={ids.to}
            type="date"
            value={to}
            onChange={(e) => {
              setOffset(0);
              setTo(e.target.value);
            }}
          />
        </div>
      </div>
      {problem ? (
        <p role="alert" className="text-sm text-destructive">
          {problem}
        </p>
      ) : (
        <EntryList ctx={ctx} filters={filters} offset={offset} onPage={setOffset} />
      )}
    </div>
  );
}

function EntryList({
  ctx,
  filters,
  offset,
  onPage,
}: {
  ctx: Ctx;
  filters: { streamer: string; kind: LedgerKind | ""; from: string; to: string };
  offset: number;
  onPage: (offset: number) => void;
}) {
  const data = useList(ctx, () => ledger.entries(filters, offset), [JSON.stringify(filters)], offset);
  return (
    <div className="space-y-3">
      {data.retry}
      {data.data && data.data.entries.length === 0 && (
        <p className="text-muted-foreground">No entries here.</p>
      )}
      {data.data && data.data.entries.length > 0 && (
        <table className="w-full text-left">
          <caption className="sr-only">Shadow ledger entries, newest first</caption>
          <thead>
            <tr>
              <th scope="col">Posted</th>
              <th scope="col">Kind</th>
              <th scope="col">Amount</th>
              <th scope="col">Provider</th>
              <th scope="col">Creator</th>
            </tr>
          </thead>
          <tbody>
            {data.data.entries.map((e) => (
              <tr key={e.id}>
                <td>{when(e.posted_at)}</td>
                <td>
                  {kindText(e.entry_kind)} ({e.component})
                </td>
                <td>
                  {inr(e.amount_inr_paise)}
                  {e.currency !== "INR" ? ` (${major(e.amount_minor, e.currency)})` : ""}
                </td>
                <td>{e.provider}</td>
                <td className="break-all">{e.streamer_id}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {data.data && <Pager offset={data.shownOffset} count={data.data.entries.length} onPage={onPage} />}
    </div>
  );
}

function Fx({ ctx }: { ctx: Ctx }) {
  const [streamer, setStreamer] = useState("");
  const data = useList(ctx, () => ledger.fx(streamer), [streamer]);
  const fx = data.data;
  return (
    <div className="space-y-3">
      <CreatorPick ctx={ctx} value={streamer} optional onChange={setStreamer} />
      {data.retry}
      {fx && (
        <>
          <p>
            Unsettled: {fx.unsettled_count} provisional record{fx.unsettled_count === 1 ? "" : "s"},{" "}
            {inr(fx.unsettled_inr_paise)}. A provisional conversion not yet explained by settlement blocks its
            payout.
          </p>
          {fx.records.length === 0 && <p className="text-muted-foreground">No FX records.</p>}
          <ul className="space-y-1">
            {fx.records.map((r) => (
              <li key={r.donation_id}>
                {r.settled ? "Settled" : "Unsettled"} · {major(r.amount_minor, r.currency)} →{" "}
                {inr(r.amount_inr_paise)} at {r.exchange_rate_inr} ({r.rate_source}, {r.rate_date}) · recorded{" "}
                {when(r.recorded_at)}
              </li>
            ))}
          </ul>
        </>
      )}
    </div>
  );
}
