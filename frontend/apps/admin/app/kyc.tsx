"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useEffect, useId, useState, type FormEvent, type ReactNode } from "react";
import {
  creators,
  kyc,
  outcomeOf,
  readProblem,
  users,
  type Block,
  type Creator,
  type CreatorKyc,
  type Ctx,
  type AdminUser,
  type Enforcement,
  type EnforcementEvent,
  type EnforcementPreview,
  type UserKyc,
} from "../lib/admin";
import { Retry, when } from "./applications";
import { IdentityMatches } from "./identity-matches";
import { Pager, useList } from "./paging";
import { useGuard } from "./approval";

/**
 * KYC (phase 5e): the enforcement state with its events and preview, a creator's KYC (restrictions and grace) and an
 * account's verification. Only what the API returns is shown: statuses and labels, never a document number, PAN or
 * provider payload, and nothing goes into a URL, a log or browser storage. No API route changes enforcement, grants
 * grace or lifts a restriction (operator only), so none is offered. Adding a restriction, revoking grace and a refresh
 * are always asked first; clearing a payout hold is kyc.payout_hold.clear (a passkey once enforcement is active).
 * A restriction is never sent twice: the API adds a new one on every call, and only the operator can lift it.
 */
type Note = { tone: "info" | "error"; text: ReactNode; until?: string } | null;
const BLOCK: Record<string, string> = {
  not_found: "not found",
  not_active: "not live",
  restricted: "restricted",
  no_owner: "no owner",
  kyc_required: "owner's identity not verified",
};
const blockWords = (b: Block) => (b ? `no new donations (${BLOCK[b] ?? b})` : "can take donations");
const REASONS: [string, string][] = [
  ["identity_concern", "Identity concern"],
  ["owner_dispute", "Owner dispute"],
  ["fraud_review", "Fraud review"],
  ["kyc_lost", "Verification lost"],
  ["admin_hold", "Administrative hold"],
];
const STATE: Record<string, string> = {
  none: "Not started",
  in_progress: "Started",
  in_review: "Being reviewed",
  approved: "Verified",
  declined: "Declined",
  expired: "Expired",
  not_completed: "Not completed",
  reverification_required: "Needs a new verification",
};

export function Kyc({ ctx }: { ctx: Ctx }) {
  const { guard, panel, cancel } = useGuard(ctx);
  const [creator, setCreator] = useState<Creator | null>(null);
  const [account, setAccount] = useState<AdminUser | null>(null);
  const [asked, setAsked] = useState(0); // re-reads the enforcement overview after a change
  return (
    <section aria-labelledby="kyc-heading" className="space-y-6">
      <h2 id="kyc-heading" className="text-lg font-semibold">
        Identity verification (KYC)
      </h2>
      <EnforcementView ctx={ctx} asked={asked} />
      <IdentityMatches ctx={ctx} />
      {panel}
      <Picker
        title="A creator's KYC"
        label="Creator name or address"
        search={async (q) => {
          const r = await creators.list(q, "", 0);
          return r.ok
            ? {
                ok: true,
                rows: r.data.creators.map((c) => ({ id: c.id, label: `${c.name} (/${c.slug})`, row: c })),
              }
            : r;
        }}
        ctx={ctx}
        onPick={(row) => {
          cancel();
          setCreator(row as Creator | null);
        }}
      />
      {creator && (
        <CreatorKycView
          key={creator.id}
          creator={creator}
          ctx={ctx}
          guard={guard}
          onChanged={() => setAsked((n) => n + 1)}
        />
      )}
      <Picker
        title="An account's verification"
        label="Email or username"
        search={async (q) => {
          const r = await users.list(q, "", "", 0);
          return r.ok
            ? { ok: true, rows: r.data.users.map((u) => ({ id: u.id, label: u.email, row: u })) }
            : r;
        }}
        ctx={ctx}
        onPick={(row) => {
          cancel();
          setAccount(row as AdminUser | null);
        }}
      />
      {account && <AccountKycView key={account.id} account={account} ctx={ctx} guard={guard} />}
    </section>
  );
}

type Guard = ReturnType<typeof useGuard>["guard"];

/** One change at a time, read back whatever the answer; the session or passkey state goes back to the shell. */
export function useRun(ctx: Ctx, reread: () => void) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<Note>(null);
  const until = note?.until;
  // a notice that names a time to act by goes with it (the bank's minute must still fit, as the server counts it);
  // the clock is read every second: a single long timer would stop while the PC sleeps
  useEffect(() => {
    if (!until) return;
    const timer = setInterval(() => Date.now() >= Date.parse(until) - 60_000 && setNote(null), 1_000);
    return () => clearInterval(timer);
  }, [until]);
  async function run<T>(
    send: () => Promise<ApiResult<T>>,
    done: (data: T) => string,
    ends?: (data: T) => string,
  ) {
    if (busy) return false;
    setBusy(true);
    setNote(null);
    const r = await send();
    setBusy(false);
    const o = outcomeOf(r);
    if (o.kind === "signedOut" || o.kind === "passkey") {
      ctx.recheck();
      return false;
    }
    reread();
    if (o.kind === "done" && r.ok) {
      setNote({ tone: "info", text: done(r.data), until: ends?.(r.data) });
      return true;
    }
    setNote({ tone: "error", text: o.kind === "done" ? "Unexpected answer." : o.text });
    return false;
  }
  return { busy, note, run, forget: () => setNote(null) };
}

function EnforcementView({ ctx, asked }: { ctx: Ctx; asked: number }) {
  const [data, setData] = useState<{ e: Enforcement; preview: EnforcementPreview } | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let live = true;
    void Promise.all([kyc.enforcement(), kyc.preview()]).then(([e, p]) => {
      if (!live) return;
      for (const r of [e, p]) {
        const o = outcomeOf(r);
        if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      }
      setFailed(readProblem(e) ?? readProblem(p));
      if (e.ok && p.ok) setData({ e: e.data, preview: p.data });
    });
    return () => {
      live = false;
    };
  }, [ctx, asked, retry]);
  if (failed) return <Retry text={failed} onRetry={() => setRetry((n) => n + 1)} />;
  if (!data) return <p className="text-muted-foreground">Loading…</p>;
  const { e, preview } = data;
  const losing = preview.creators.filter((c) => !c.block_now && c.block_when_active);
  return (
    <section
      aria-labelledby="enforcement-heading"
      className="space-y-2 rounded-md border border-border p-3 text-sm"
    >
      <h3 id="enforcement-heading" className="font-semibold">
        Enforcement: {e.enforcement.state}
      </h3>
      <p className="text-muted-foreground">
        Only HyperChat&apos;s operator can activate or close enforcement, grant grace or lift a restriction;
        this page cannot.
      </p>
      {e.witness.problem && <Alert tone="error">Restore witness problem: {e.witness.problem}.</Alert>}
      {e.new_donations_fail_closed && (
        <Alert tone="error">New donations are refused everywhere until this is fixed.</Alert>
      )}
      <p>
        {e.open_restrictions} open restriction(s) · {e.open_grace_grants} open grace grant(s) · grace at most{" "}
        {e.enforcement.grace_max_days} days
      </p>
      <p>
        Preview: {preview.summary.eligible_now} of {preview.summary.creators} creators can take donations now;{" "}
        {preview.summary.eligible_when_active} would when enforcement is active (
        {preview.summary.would_lose_new_donations_when_active} would lose new donations).
      </p>
      {losing.length > 0 && (
        <p className="text-muted-foreground">
          Would lose new donations when active: {losing.map((c) => `/${c.streamer_slug}`).join(", ")}
        </p>
      )}
      <EnforcementEvents ctx={ctx} asked={asked} />
    </section>
  );
}

/** The enforcement events, newest first, 50 a page (the route takes limit and offset). */
function EnforcementEvents({ ctx, asked }: { ctx: Ctx; asked: number }) {
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, retry } = useList<{ events: EnforcementEvent[] }>(
    ctx,
    () => kyc.events(offset),
    [],
    offset,
    asked,
  );
  return (
    <details>
      <summary className="cursor-pointer">Enforcement events</summary>
      <div className="mt-2 space-y-2">
        {retry}
        {data && data.events.length === 0 && <p className="text-muted-foreground">No events.</p>}
        <ul className="space-y-1">
          {data?.events.map((ev, i) => (
            <li key={`${shownOffset + i}`}>
              {when(ev.created_at)} · {ev.action}
              {ev.operator ? ` · ${ev.operator}` : ""}
            </li>
          ))}
        </ul>
        {data && <Pager offset={shownOffset} count={data.events.length} onPage={setOffset} />}
      </div>
    </details>
  );
}

type Rows = { ok: true; rows: { id: string; label: string; row: unknown }[] } | ApiResult<unknown>;

function Picker({
  title,
  label,
  search,
  ctx,
  onPick,
}: {
  title: string;
  label: string;
  search: (q: string) => Promise<Rows>;
  ctx: Ctx;
  onPick: (row: unknown | null) => void;
}) {
  const id = useId();
  const [q, setQ] = useState("");
  const [rows, setRows] = useState<{ id: string; label: string; row: unknown }[] | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!q.trim()) return;
    const r = await search(q.trim());
    if ("rows" in r) {
      setProblem(null);
      return setRows(r.rows);
    }
    const o = outcomeOf(r as ApiResult<unknown>);
    if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
    setProblem(readProblem(r as ApiResult<unknown>));
  }
  return (
    <section aria-labelledby={`${id}-h`} className="space-y-2">
      <h3 id={`${id}-h`} className="font-semibold">
        {title}
      </h3>
      <form method="post" onSubmit={(e) => void submit(e)} className="flex flex-wrap items-end gap-2">
        <div className="flex flex-col gap-1">
          <Label htmlFor={id}>{label}</Label>
          <Input
            id={id}
            value={q}
            autoComplete="off"
            maxLength={200}
            onChange={(e) => setQ(e.target.value)}
          />
        </div>
        <Button type="submit" size="sm" variant="secondary">
          Find
        </Button>
      </form>
      {problem && <Alert tone="error">{problem}</Alert>}
      {rows && rows.length === 0 && <p className="text-sm text-muted-foreground">Nothing found.</p>}
      {rows && rows.length > 0 && (
        <ul className="flex flex-wrap gap-2">
          {rows.slice(0, 20).map((r) => (
            <li key={r.id}>
              <Button size="sm" variant="secondary" onClick={() => onPick(r.row)}>
                {r.label}
              </Button>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function CreatorKycView({
  creator,
  ctx,
  guard,
  onChanged,
}: {
  creator: Creator;
  ctx: Ctx;
  guard: Guard;
  onChanged: () => void;
}) {
  const [view, setView] = useState<CreatorKyc | null>(null);
  const [graceOpen, setGraceOpen] = useState(false); // an unrevoked grant that has not expired, as of the read
  const [failed, setFailed] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  const { busy, note, run } = useRun(ctx, () => {
    setAsked((n) => n + 1);
    onChanged();
  });
  const ids = { reason: useId(), note: useId(), grace: useId() };
  const [reason, setReason] = useState("identity_concern");
  const [text, setText] = useState("");
  const [graceReason, setGraceReason] = useState("");
  useEffect(() => {
    let live = true;
    void kyc.creator(creator.id).then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      setFailed(readProblem(r));
      if (r.ok) {
        setView(r.data);
        // kyc_revoke_grace ends only unrevoked grants that have not expired (expires_at > now())
        setGraceOpen(r.data.grace_grants.some((g) => !g.revoked_at && Date.parse(g.expires_at) > Date.now()));
      }
    });
    return () => {
      live = false;
    };
  }, [creator.id, asked, ctx]);
  const who = `"${creator.name}" (/${creator.slug})`;
  const target = `creator:${creator.id}`;
  return (
    <section
      aria-labelledby={`ckyc-${creator.id}`}
      className="space-y-3 rounded-md border border-border p-3 text-sm"
    >
      <h4 id={`ckyc-${creator.id}`} className="font-semibold">
        {creator.name} <span className="font-normal text-muted-foreground">/{creator.slug}</span>
      </h4>
      {failed && <Retry text={failed} onRetry={() => setAsked((n) => n + 1)} />}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {view && (
        <>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
            <dt className="text-muted-foreground">Now</dt>
            <dd>{blockWords(view.block_now)}</dd>
            <dt className="text-muted-foreground">When enforcement is active</dt>
            <dd>{blockWords(view.block_when_active)}</dd>
            <dt className="text-muted-foreground">Owner</dt>
            <dd>
              {view.owner_id
                ? view.owner_kyc_approved
                  ? "identity verified"
                  : "identity not verified"
                : "none"}
              {view.owner_id && !view.owner_active ? " · inactive" : ""}
            </dd>
            <dt className="text-muted-foreground">Grace</dt>
            <dd>{view.grace_expires_at ? `until ${when(view.grace_expires_at)}` : "none"}</dd>
          </dl>
          {view.restrictions.length > 0 && (
            <ul className="space-y-1">
              {view.restrictions.map((r) => (
                <li key={r.id}>
                  Restriction: {r.reason} · {when(r.created_at)}
                  {r.lifted_at ? ` · lifted ${when(r.lifted_at)}` : " · open (only the operator can lift it)"}
                  {r.note ? ` · ${r.note}` : ""}
                </li>
              ))}
            </ul>
          )}
          <form
            method="post"
            className="flex flex-wrap items-end gap-2"
            onSubmit={(e) => {
              e.preventDefault();
              const body = { reason, note: text.trim() || null };
              void run(
                () =>
                  guard(
                    { action: "kyc.restriction.add", target },
                    body,
                    () => kyc.restrict(creator.id, body),
                    {
                      passkey: false,
                      who,
                    },
                  ),
                () => "Restriction added.",
              ).then((ok) => ok && setText(""));
            }}
          >
            <div className="flex flex-col gap-1">
              <Label htmlFor={ids.reason}>Restriction reason</Label>
              <select
                id={ids.reason}
                value={reason}
                onChange={(e) => setReason(e.target.value)}
                className="h-10 rounded-md border border-border bg-background px-3"
              >
                {REASONS.map(([v, l]) => (
                  <option key={v} value={v}>
                    {l}
                  </option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-1">
              <Label htmlFor={ids.note}>Note (optional)</Label>
              <Input id={ids.note} value={text} maxLength={500} onChange={(e) => setText(e.target.value)} />
            </div>
            <Button type="submit" size="sm" variant="secondary" disabled={busy}>
              Restrict…
            </Button>
          </form>
          {graceOpen && (
            <form
              method="post"
              className="flex flex-wrap items-end gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                const r = graceReason.trim().replace(/\s+/g, " ");
                if (!r) return;
                void run(
                  () =>
                    guard(
                      { action: "kyc.grace.revoke", target },
                      { reason: r },
                      () => kyc.revokeGrace(creator.id, r),
                      {
                        passkey: false,
                        who,
                      },
                    ),
                  (d) => `${d.revoked} grace grant(s) ended.`,
                ).then((ok) => ok && setGraceReason(""));
              }}
            >
              <div className="flex flex-col gap-1">
                <Label htmlFor={ids.grace}>Reason for ending grace (required)</Label>
                <Input
                  id={ids.grace}
                  value={graceReason}
                  maxLength={500}
                  onChange={(e) => setGraceReason(e.target.value)}
                />
              </div>
              <Button type="submit" size="sm" variant="secondary" disabled={busy || !graceReason.trim()}>
                End grace…
              </Button>
            </form>
          )}
        </>
      )}
    </section>
  );
}

function AccountKycView({ account, ctx, guard }: { account: AdminUser; ctx: Ctx; guard: Guard }) {
  const [view, setView] = useState<UserKyc | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  const { busy, note, run } = useRun(ctx, () => setAsked((n) => n + 1));
  const id = useId();
  const [reason, setReason] = useState("");
  useEffect(() => {
    let live = true;
    void kyc.user(account.id).then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      setFailed(readProblem(r));
      if (r.ok) setView(r.data);
    });
    return () => {
      live = false;
    };
  }, [account.id, asked, ctx]);
  const target = `user:${account.id}`;
  return (
    <section
      aria-labelledby={`ukyc-${account.id}`}
      className="space-y-3 rounded-md border border-border p-3 text-sm"
    >
      <h4 id={`ukyc-${account.id}`} className="break-all font-semibold">
        {account.email}
      </h4>
      {failed && <Retry text={failed} onRetry={() => setAsked((n) => n + 1)} />}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {view && (
        <>
          <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
            <dt className="text-muted-foreground">Verification</dt>
            <dd>
              {STATE[view.state] ?? view.state}
              {view.updated_at ? ` · ${when(view.updated_at)}` : ""}
            </dd>
            <dt className="text-muted-foreground">PAN</dt>
            <dd>
              {view.pan_status === "pan_verified"
                ? "verified with a PAN card"
                : view.pan_status === "non_pan"
                  ? "verified without a PAN card"
                  : "not verified"}
            </dd>
            <dt className="text-muted-foreground">Payouts</dt>
            <dd>{view.payout_hold.held ? `on hold since ${when(view.payout_hold.since)}` : "not held"}</dd>
            <dt className="text-muted-foreground">Attempts</dt>
            <dd>{view.sessions.length}</dd>
          </dl>
          <Button
            size="sm"
            variant="secondary"
            disabled={busy}
            onClick={() =>
              void run(
                () =>
                  guard({ action: "kyc.refresh", target }, {}, () => kyc.refresh(account.id), {
                    passkey: false,
                    who: account.email,
                  }),
                (d) => `Asked again: ${d.refresh ?? "done"}.`,
              )
            }
          >
            Ask the provider again…
          </Button>
          {view.payout_hold.held && (
            <form
              method="post"
              className="flex flex-wrap items-end gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                const r = reason.trim().replace(/\s+/g, " ");
                if (!r) return;
                void run(
                  () =>
                    guard(
                      { action: "kyc.payout_hold.clear", target },
                      { reason: r },
                      (g) => kyc.clearHold(account.id, r, g),
                      {
                        who: account.email,
                      },
                    ),
                  () => "Payout hold released.",
                ).then((ok) => ok && setReason(""));
              }}
            >
              <div className="flex flex-col gap-1">
                <Label htmlFor={id}>Reason for releasing the payout hold (required)</Label>
                <Input id={id} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
              </div>
              <Button type="submit" size="sm" variant="secondary" disabled={busy || !reason.trim()}>
                Release payout hold…
              </Button>
            </form>
          )}
        </>
      )}
    </section>
  );
}
