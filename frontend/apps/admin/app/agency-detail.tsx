"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useState } from "react";
import {
  type AgencyMarginRow,
  agencyDetail,
  major,
  type Agency,
  type Ctx,
  type MarginWarning,
} from "../lib/admin";
import { when } from "./applications";
import type { useGuard } from "./approval";
import type { useRun } from "./kyc";
import { useList } from "./paging";

/**
 * The parts of one agency's screen beyond the list row (0080, 0081): suspend and reinstate, commission margins and
 * renegotiation warnings. Admin only; nothing of the margins reaches the agency portal or a creator.
 */
const CAUSES: [string, string][] = [
  ["agency_request", "The agency asked"],
  ["admin_decision", "Our decision"],
  ["for_cause", "For cause (opens a hold only the owner can close)"],
];

export function AgencyStatus({
  agency: a,
  guard,
  busy,
  run,
  who,
}: {
  agency: Agency;
  guard: ReturnType<typeof useGuard>["guard"];
  busy: boolean;
  run: ReturnType<typeof useRun>["run"];
  who: string;
}) {
  const ids = { cause: useId(), note: useId() };
  const [cause, setCause] = useState("agency_request");
  const [text, setText] = useState("");
  const suspending = a.status === "active";
  if (!suspending && a.status !== "suspended") return null;
  return (
    <form
      method="post"
      aria-label={suspending ? "Suspend the agency" : "Reinstate the agency"}
      className="flex flex-wrap items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        const note = text.trim();
        if (!note) return;
        void run(
          () =>
            suspending
              ? guard(
                  { action: "agency.suspend", target: `agency:${a.id}` },
                  { cause },
                  (g) => agencyDetail.suspend(a.id, { cause, note }, g),
                  { who },
                )
              : guard(
                  { action: "agency.reinstate", target: `agency:${a.id}` },
                  {},
                  (g) => agencyDetail.reinstate(a.id, { note }, g),
                  { who },
                ),
          () => (suspending ? "The agency is suspended." : "The agency is reinstated."),
        ).then((ok) => ok && setText(""));
      }}
    >
      {suspending && (
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.cause}>Why suspend it</Label>
          <select
            id={ids.cause}
            value={cause}
            onChange={(e) => setCause(e.target.value)}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            {CAUSES.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
      )}
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.note}>{suspending ? "Suspension note" : "Reinstatement note"} (required)</Label>
        <Input id={ids.note} value={text} maxLength={500} onChange={(e) => setText(e.target.value)} />
      </div>
      <Button type="submit" size="sm" variant="secondary" disabled={busy || !text.trim()}>
        {suspending ? "Suspend the agency…" : "Reinstate the agency…"}
      </Button>
    </form>
  );
}

const rate = (bp: number | null) => (bp == null ? "unknown" : `${bp / 100}%`);
const warningText = (w: MarginWarning) =>
  `${w.warning.replaceAll("_", " ")}: commission ${rate(w.rate_bp)}, platform fee ${rate(w.fee_bp)}, cost ${rate(w.cost_bp)}, margin ${rate(w.margin_bp)}`;

/**
 * 0081 sums cost and margin over the donations whose cost is known, so a 0 there can mean "nothing known". An amount
 * is shown bare only when no donation was left out.
 */
function costed(p: AgencyMarginRow, minor: number) {
  if (!p.cost_unknown) return major(minor, p.currency);
  if (p.cost_unknown >= p.donations) return "unknown";
  return `${major(minor, p.currency)} partial: ${p.cost_unknown} of ${p.donations} donation(s) without a known cost`;
}

function netMargin(rows: AgencyMarginRow[], inr: { net_margin_paise: number; loss_paise: number }) {
  const unknown = rows.reduce((n, p) => n + p.cost_unknown, 0);
  const left = `${unknown} donation(s) left out for unknown cost`;
  if (unknown && rows.every((p) => p.cost_unknown >= p.donations))
    return `Net margin unknown: ${left}, and no donation has a known cost.`;
  return `Net margin ${major(inr.net_margin_paise, "INR")}, of which losses ${major(inr.loss_paise, "INR")} (recorded INR amounts)${unknown ? `. Partial: ${left}` : ""}.`;
}

export function AgencyProfile({ agencyId, ctx }: { agencyId: string; ctx: Ctx }) {
  const [shown, setShown] = useState(false);
  if (!shown)
    return (
      <Button size="sm" variant="secondary" onClick={() => setShown(true)}>
        Show the agency&apos;s profile
      </Button>
    );
  return <Profile agencyId={agencyId} ctx={ctx} />;
}

function Logo({ agencyId, ctx }: { agencyId: string; ctx: Ctx }) {
  const { data, retry } = useList(ctx, () => agencyDetail.logo(agencyId), [agencyId]);
  if (!data) return retry || <p className="text-muted-foreground">Loading the logo…</p>;
  // eslint-disable-next-line @next/next/no-img-element -- a data: URL read with the session: nothing to optimise
  return <img src={data} alt="The agency's logo" className="max-h-40 max-w-full rounded-md border" />;
}

/** The agency's own statements (0119), read only and shown as text: a website it typed is not made a link. */
function Profile({ agencyId, ctx }: { agencyId: string; ctx: Ctx }) {
  const { data, retry } = useList(ctx, () => agencyDetail.profile(agencyId), [agencyId]);
  const p = data?.profile;
  return (
    <section aria-label="Agency profile" className="space-y-2">
      <h4 className="font-semibold">Agency profile</h4>
      {retry}
      {data && p && (
        <>
          <p>
            Contact: {p.contact.name} · {p.contact.email} · {p.contact.phone ?? "no phone"}
          </p>
          <p>Website: {p.website ?? "none"}</p>
          <p>Social links: {p.social_links.length ? p.social_links.join(", ") : "none"}</p>
          <p className="whitespace-pre-wrap">{p.description}</p>
          <p>Logo: {p.logo ? `${p.logo.width} × ${p.logo.height} pixels` : "none"}</p>
          {p.logo && <Logo agencyId={agencyId} ctx={ctx} />}
          <h5 className="font-semibold">Recent changes</h5>
          {data.changes.length === 0 && <p className="text-muted-foreground">No changes by the agency.</p>}
          <ul className="text-muted-foreground">
            {data.changes.map((c, i) => (
              <li key={i}>
                {when(c.at)}: {c.fields.join(", ").replaceAll("_", " ")}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

export function AgencyMargins({ agencyId, ctx }: { agencyId: string; ctx: Ctx }) {
  const [shown, setShown] = useState(false);
  if (!shown)
    return (
      <Button size="sm" variant="secondary" onClick={() => setShown(true)}>
        Show commission margins
      </Button>
    );
  return <Margins agencyId={agencyId} ctx={ctx} />;
}

function Margins({ agencyId, ctx }: { agencyId: string; ctx: Ctx }) {
  const { data, retry } = useList(ctx, () => agencyDetail.margins(agencyId), [agencyId]);
  return (
    <section aria-label="Commission margins" className="space-y-2">
      <h4 className="font-semibold">Commission margins</h4>
      <p className="text-muted-foreground">
        Cost is an estimate on the gross before refunds; platform share and commission are net of refunds.
      </p>
      {retry}
      {data?.warnings.map((w) => (
        <Alert key={`${w.affiliation_id}:${w.warning}`} tone="error">
          {warningText(w)}
        </Alert>
      ))}
      {data && data.partnerships.length === 0 && (
        <p className="text-muted-foreground">No donations through this agency yet.</p>
      )}
      {data && data.partnerships.length > 0 && (
        <>
          <table className="w-full text-left">
            <caption className="sr-only">Margins per partnership and currency</caption>
            <thead>
              <tr>
                <th scope="col">Partnership</th>
                <th scope="col">Gross</th>
                <th scope="col">Platform</th>
                <th scope="col">Commission</th>
                <th scope="col">Cost (est.)</th>
                <th scope="col">Margin</th>
              </tr>
            </thead>
            <tbody>
              {data.partnerships.map((p) => (
                <tr key={`${p.affiliation_id}:${p.currency}`}>
                  <td className="break-all font-mono text-xs">{p.affiliation_id}</td>
                  <td>{major(p.gross_minor, p.currency)}</td>
                  <td>{major(p.platform_minor, p.currency)}</td>
                  <td>
                    {major(p.commission_minor, p.currency)}
                    {p.commission_held_minor ? ` (${major(p.commission_held_minor, p.currency)} held)` : ""}
                  </td>
                  <td>{costed(p, p.cost_minor)}</td>
                  <td>{costed(p, p.margin_minor)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p>{netMargin(data.partnerships, data.summary.inr_total)}</p>
        </>
      )}
    </section>
  );
}

export function MarginWarnings({ ctx, names }: { ctx: Ctx; names: Map<string, string> }) {
  const [shown, setShown] = useState(false);
  if (!shown)
    return (
      <Button size="sm" variant="secondary" onClick={() => setShown(true)}>
        Show renegotiation warnings
      </Button>
    );
  return <Warnings ctx={ctx} names={names} />;
}

function Warnings({ ctx, names }: { ctx: Ctx; names: Map<string, string> }) {
  const { data, retry } = useList(ctx, () => agencyDetail.warnings(), []);
  return (
    <section aria-label="Renegotiation warnings" className="space-y-2">
      {retry}
      {data && data.warnings.length === 0 && <p className="text-muted-foreground">No warnings.</p>}
      <ul className="space-y-1">
        {data?.warnings.map((w) => (
          <li key={`${w.affiliation_id}:${w.warning}`}>
            <span className="font-medium">{names.get(w.agency_id!) ?? w.agency_id}</span> · {warningText(w)}
          </li>
        ))}
      </ul>
    </section>
  );
}
