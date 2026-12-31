"use client";

import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useEffect, useId, useState, type FormEvent, type ReactNode } from "react";
import {
  ops,
  outcomeOf,
  readProblem,
  type AdminDonation,
  type AuditEvent,
  type AuditFilters,
  type AuditPage,
  type Capture,
  type Ctx,
  type DeliveryStatus,
  type EmailDeliveries,
  type EmailDelivery,
  type Job,
  type PaymentHealth,
  type Resolution,
  type SystemAlert,
} from "../lib/admin";
import { plain } from "../lib/text";
import { amountText, captureApproval, CHECK_BEFORE_REFUND, refundedText } from "../lib/refunds";
import { Retry, when } from "./applications";
import { Ledger } from "./ledger";
import { Pager, useList } from "./paging";
import { RefundQueue } from "./refund-queue";
import { useGuard } from "./approval";

/**
 * Operations and payments (phase 5f): donations, jobs, alerts, payment health and integrity are read only. The one
 * change is recording how a captured payment without a donation was settled; it always takes the passkey and only
 * records (the refund itself is made by hand in the Razorpay dashboard: the API never refunds). Confirming a queued
 * refund is the Refunds view (the queue list, B5/0089). Donor names and messages appear on screen only, never
 * in a URL, a log or browser storage; stored media addresses are private and never loaded.
 */
type View = "donations" | "jobs" | "alerts" | "emails" | "payments" | "refunds" | "ledger" | "audit";
const money = (paise: number | null, currency: string | null) =>
  paise == null ? "" : `${(paise / 100).toFixed(2)} ${currency ?? ""}`.trim();

export function Operations({ ctx }: { ctx: Ctx }) {
  const [view, setView] = useState<View>("donations");
  const mail = useRead<EmailDeliveries>(ctx, () => ops.emails("", 0), []);
  const missed = mail.data?.attention;
  return (
    <section aria-labelledby="ops-heading" className="space-y-4">
      <h2 id="ops-heading" className="text-lg font-semibold">
        Operations and payments
      </h2>
      {mail.retry}
      {missed && missed.failed + missed.expired + missed.unknown > 0 && (
        <p className="text-sm">
          Emails that need a look: {missed.failed} not accepted, {missed.expired} expired, {missed.unknown}{" "}
          maybe delivered.
        </p>
      )}
      <div className="flex flex-wrap gap-2" role="group" aria-label="Operations views">
        {(
          [
            ["donations", "Donations"],
            ["jobs", "Jobs"],
            ["alerts", "Alerts"],
            ["emails", "Emails"],
            ["payments", "Payments"],
            ["refunds", "Refunds"],
            ["ledger", "Ledger (shadow)"],
            ["audit", "Audit log"],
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
      {view === "donations" && <Donations ctx={ctx} />}
      {view === "jobs" && <Jobs ctx={ctx} />}
      {view === "alerts" && <Alerts ctx={ctx} />}
      {view === "emails" && <Emails ctx={ctx} />}
      {view === "payments" && <Payments ctx={ctx} />}
      {view === "refunds" && <RefundQueue ctx={ctx} />}
      {view === "ledger" && <Ledger ctx={ctx} />}
      {view === "audit" && <Audit ctx={ctx} />}
    </section>
  );
}

/** A read with the shell's session and passkey rules and a retry the administrator presses. */
function useRead<T>(
  ctx: Ctx,
  read: () => Promise<import("@hyperchat/api-client").ApiResult<T>>,
  deps: unknown[],
) {
  const [data, setData] = useState<T | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  useEffect(() => {
    let live = true;
    void read().then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      setFailed(readProblem(r));
      if (r.ok) setData(r.data);
    });
    return () => {
      live = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `read` is rebuilt each render; its inputs are `deps`
  }, [ctx, asked, ...deps]);
  const retry = failed && <Retry text={failed} onRetry={() => setAsked((n) => n + 1)} />;
  return { data, retry, reread: () => setAsked((n) => n + 1) };
}

function Donations({ ctx }: { ctx: Ctx }) {
  const id = useId();
  const [streamer, setStreamer] = useState("");
  const [search, setSearch] = useState("");
  const [cursor, setCursor] = useState<string | null>(null);
  const [trail, setTrail] = useState<(string | null)[]>([]);
  const { data, retry } = useRead(ctx, () => ops.donations(search, cursor), [search, cursor]);
  return (
    <section aria-label="Donations" className="space-y-3">
      <form
        method="post"
        className="flex flex-wrap items-end gap-2"
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          setTrail([]);
          setCursor(null);
          setSearch(streamer.trim().toLowerCase());
        }}
      >
        <div className="flex flex-col gap-1">
          <Label htmlFor={id}>Creator address (optional)</Label>
          <Input id={id} value={streamer} maxLength={64} onChange={(e) => setStreamer(e.target.value)} />
        </div>
        <Button type="submit" size="sm" variant="secondary">
          Show
        </Button>
      </form>
      {retry}
      {data && data.donations.length === 0 && (
        <p className="text-muted-foreground">No paid donations here.</p>
      )}
      {data && data.donations.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border text-sm">
          {data.donations.map((d: AdminDonation) => (
            <li key={d.donation_id} className="space-y-1 px-3 py-2">
              <p>
                <span className="font-medium">{plain(d.donor_name)}</span> · {d.amount} {d.currency} (₹
                {d.net_inr} after refunds) to /{d.streamer_slug} · {d.moderation_status}
                {d.reversal_flag ? ` · ${d.reversal_flag}` : ""}
              </p>
              <p className="text-muted-foreground">
                {when(d.created_at)}
                {(d.has_voice ?? d.voice_message_url) ? " · voice message" : ""}
                {(d.has_hypersound ?? d.hypersound_url) ? " · HyperSound" : ""}
                {(d.has_media ?? d.media_url) ? " · picture" : ""}
                {d.has_media === undefined && d.media_url === undefined
                  ? " · attachments unknown: reload the page"
                  : ""}
                {d.ai_kind ? ` · AI ${d.ai_kind}` : ""}
                {d.message && d.message_visible
                  ? ` · "${plain(d.message)}"`
                  : d.message
                    ? " · message hidden"
                    : ""}
              </p>
            </li>
          ))}
        </ul>
      )}
      <div className="flex gap-2">
        <Button
          size="sm"
          variant="secondary"
          disabled={trail.length === 0}
          onClick={() => {
            setCursor(trail[trail.length - 1] ?? null);
            setTrail((t) => t.slice(0, -1));
          }}
        >
          Newer
        </Button>
        <Button
          size="sm"
          variant="secondary"
          disabled={!data?.has_more}
          onClick={() => {
            setTrail((t) => [...t, cursor]);
            setCursor(data?.next_cursor ?? null);
          }}
        >
          Older
        </Button>
      </div>
    </section>
  );
}

function Jobs({ ctx }: { ctx: Ctx }) {
  const ids = { status: useId(), kind: useId() };
  const [status, setStatus] = useState("failed");
  const [kind, setKind] = useState("");
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, retry } = useList<{ jobs: Job[] }>(
    ctx,
    () => ops.jobs(status, kind, offset),
    [status, kind],
    offset,
  );
  return (
    <section aria-label="Jobs" className="space-y-3">
      <div className="flex flex-wrap gap-2">
        <Select
          id={ids.status}
          label="Status"
          value={status}
          onChange={(v) => {
            setStatus(v);
            setOffset(0);
          }}
          options={[
            ["failed", "Failed"],
            ["queued", "Queued"],
            ["running", "Running"],
            ["succeeded", "Succeeded"],
          ]}
        />
        <Select
          id={ids.kind}
          label="Kind"
          value={kind}
          onChange={(v) => {
            setKind(v);
            setOffset(0);
          }}
          options={[
            ["", "Any"],
            ["donation_audio", "Alert audio"],
            ["transcription", "Transcription"],
            ["voice_transcription", "Transcription (before limits)"],
            ["moderator_notify", "Moderator message"],
          ]}
        />
      </div>
      {retry}
      {data && data.jobs.length === 0 && <p className="text-muted-foreground">No jobs here.</p>}
      {data && data.jobs.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border text-sm">
          {data.jobs.map((j: Job) => (
            <li key={j.id} className="px-3 py-2">
              {j.kind} · {j.status} · attempt {j.attempts} of {j.max_attempts} · {when(j.created_at)}
              {j.last_error ? ` · ${j.last_error}` : ""}
            </li>
          ))}
        </ul>
      )}
      {data && <Pager offset={shownOffset} count={data.jobs.length} onPage={setOffset} />}
    </section>
  );
}

const ENDED: Record<string, string> = {
  needs_manual_resolution: "it failed for 7 days",
  expired: "it failed for 7 days",
  given_up_before_upgrade: "sending had stopped before the upgrade",
};

/** The backend's delivery status in words. About the Discord message only, not the payment or job it reports. */
function deliveryText(d: DeliveryStatus) {
  switch (d.status) {
    case "pending_delivery":
      return "Discord: waiting to be sent";
    case "scheduled_retry":
      return `Discord: not delivered yet (${d.last_error ?? "unknown"}), next try ${when(d.next_attempt_at)}`;
    case "delivered":
      return "Discord: delivered";
    case "manual_resolution_required":
      return `Discord: not delivered, manual resolution required (${ENDED[d.ended_because ?? ""] ?? "it cannot be sent"})`;
    case "manually_resolved":
      return `Discord: not delivered, resolved by ${d.resolved_by} on ${when(d.resolved_at)}: ${d.resolved_reason}`;
  }
}

function Alerts({ ctx }: { ctx: Ctx }) {
  const id = useId();
  const [kind, setKind] = useState("");
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, retry } = useList<{ alerts: SystemAlert[] }>(
    ctx,
    () => ops.alerts(kind, offset),
    [kind],
    offset,
  );
  return (
    <section aria-label="Alerts" className="space-y-3">
      <Select
        id={id}
        label="Kind"
        value={kind}
        onChange={(v) => {
          setKind(v);
          setOffset(0);
        }}
        options={[
          ["", "Any"],
          ["job_failed", "Job failed"],
          ["payment_on_hold", "Payment on hold"],
          ["captured_without_donation", "Captured without a donation"],
          ["payment_capture_unfinalized", "Capture not finalized"],
          ["authority_changed", "Authority changed"],
          ["creator_created", "Creator created"],
          ["ledger_payout_blocked", "Payout blocked"],
        ]}
      />
      {retry}
      {data && data.alerts.length === 0 && <p className="text-muted-foreground">No alerts here.</p>}
      {data && data.alerts.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border text-sm">
          {data.alerts.map((a: SystemAlert) => (
            <li key={a.id} className="px-3 py-2">
              <span className={a.severity === "critical" || a.severity === "error" ? "font-medium" : ""}>
                {a.severity}
              </span>{" "}
              · {a.kind} · {a.code} · {when(a.created_at)}
              {contextText(a.context) && (
                <span className="block text-muted-foreground">{contextText(a.context)}</span>
              )}
              <span className="block">{deliveryText(a.delivery)}</span>
            </li>
          ))}
        </ul>
      )}
      {data && <Pager offset={shownOffset} count={data.alerts.length} onPage={setOffset} />}
    </section>
  );
}

const EMAIL_KIND: Record<EmailDelivery["kind"], string> = {
  creator_activated: "Creator activated",
  application_received: "Partner application received",
  application_decided: "Partner application decided",
};
const EMAIL_STATE: Record<EmailDelivery["state"], string> = {
  failed: "Not accepted",
  expired: "Expired, never sent",
  unknown: "Maybe delivered",
  waiting: "Waiting",
  sending: "Being sent",
  sent: "Sent",
  superseded: "No longer true, not sent",
};

/** The stored emails, read only: there is no "send again". The address is on the creator's or application's page. */
function Emails({ ctx }: { ctx: Ctx }) {
  const id = useId();
  const [state, setState] = useState("failed");
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, retry } = useList<EmailDeliveries>(
    ctx,
    () => ops.emails(state, offset),
    [state],
    offset,
  );
  return (
    <section aria-label="Emails" className="space-y-3">
      <Select
        id={id}
        label="State"
        value={state}
        onChange={(v) => {
          setState(v);
          setOffset(0);
        }}
        options={[...Object.entries(EMAIL_STATE), ["", "Any"]]}
      />
      {retry}
      {data && data.deliveries.length === 0 && <p className="text-muted-foreground">No emails here.</p>}
      {data && data.deliveries.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border text-sm">
          {data.deliveries.map((e) => (
            <li key={e.id} className="px-3 py-2">
              <span className="font-medium">{EMAIL_KIND[e.kind]}</span> · {e.slug ?? e.subject_id} ·{" "}
              {EMAIL_STATE[e.state]} · {e.tries === 1 ? "1 try" : `${e.tries} tries`}
              {e.reason && ` · ${words(e.reason)}`} · {when(e.as_of)}
              {e.next_try_at && ` · next try ${when(e.next_try_at)}`}
            </li>
          ))}
        </ul>
      )}
      {data && (
        <Pager offset={shownOffset} count={data.deliveries.length} total={data.total} onPage={setOffset} />
      )}
    </section>
  );
}

const ACTOR: Record<AuditEvent["actor_type"], string> = {
  account: "account",
  agency: "the agency",
  moderator: "a moderator",
  operator: "operator",
  automatic: "automatic",
  unknown: "not recorded",
};
/** How the account was established. "Session" is what HyperChat's server said; only a passkey proves who it was. */
const PROOF = {
  passkey: "proved by passkey",
  session: "named by the server, no passkey",
  operator: "recorded by the operator",
  unknown: "no proof recorded",
};
const words = (code: string) => code.replaceAll("_", " ");
const NO_FILTERS: AuditFilters = { area: "", subject: "", from: "", to: "" };

/** Recorded changes (docs/admin-audit-log.md). The API never returns a note, a name or an address; nor does this. */
function Audit({ ctx }: { ctx: Ctx }) {
  const ids = { area: useId(), subject: useId(), from: useId(), to: useId() };
  const [form, setForm] = useState(NO_FILTERS);
  const [search, setSearch] = useState(NO_FILTERS);
  const [offset, setOffset] = useState(0);
  const { data, shownOffset, retry } = useList<AuditPage>(
    ctx,
    () => ops.audit(search, offset),
    [search],
    offset,
  );
  const set = (key: keyof AuditFilters) => (value: string) => setForm((f) => ({ ...f, [key]: value }));
  return (
    <section aria-label="Audit log" className="space-y-3">
      <form
        method="post"
        className="flex flex-wrap items-end gap-2"
        onSubmit={(e: FormEvent) => {
          e.preventDefault();
          setOffset(0);
          setSearch({ ...form, subject: form.subject.trim() });
        }}
      >
        <Select
          id={ids.area}
          label="Area"
          value={form.area}
          onChange={set("area")}
          options={[
            ["", "Any"],
            ["creators", "Creators"],
            ["applications", "Applications"],
            ["kyc", "KYC rules"],
            ["moderation", "Moderation"],
            ["agencies", "Agencies"],
            ["payments", "Payments"],
            ["accounts", "Accounts"],
            ["operations", "Closed operations"],
          ]}
        />
        {(
          [
            ["subject", "ID of the creator, account, application or agency (optional)", "text"],
            ["from", "From (UTC)", "date"],
            ["to", "Until, not included (UTC)", "date"],
          ] as const
        ).map(([key, label, type]) => (
          <div key={key} className="flex flex-col gap-1">
            <Label htmlFor={ids[key]}>{label}</Label>
            <Input
              id={ids[key]}
              type={type}
              value={form[key]}
              maxLength={36}
              onChange={(e) => set(key)(e.target.value)}
            />
          </div>
        ))}
        <Button type="submit" size="sm" variant="secondary">
          Show
        </Button>
      </form>
      <p className="text-sm text-muted-foreground">
        Without dates: the last 30 days.
        {data && ` Account changes are recorded since ${when(data.accounts_since)}.`}
      </p>
      {retry}
      {data && data.events.length === 0 && <p className="text-muted-foreground">No recorded changes here.</p>}
      {data && data.events.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border text-sm">
          {data.events.map((e: AuditEvent, i) => (
            <li key={shownOffset + i} className="space-y-1 px-3 py-2">
              <p>
                <span className="font-medium">{words(e.action)}</span>
                {e.from_status || e.to_status
                  ? ` · ${e.from_status ?? "none"} → ${e.to_status ?? "none"}`
                  : ""}{" "}
                · {when(e.created_at)}
              </p>
              <p className="break-all text-muted-foreground">
                {words(e.subject_type)} {e.subject_id ?? ""} · by {ACTOR[e.actor_type]} {e.actor_id ?? ""}
                {e.actor_type === "account" && ` · ${PROOF[e.proof ?? "unknown"]}`}
                {e.has_note ? " · has a note" : ""}
              </p>
            </li>
          ))}
        </ul>
      )}
      {data && (
        <Pager offset={shownOffset} count={data.events.length} total={data.total} onPage={setOffset} />
      )}
    </section>
  );
}

function Payments({ ctx }: { ctx: Ctx }) {
  const { guard, panel } = useGuard(ctx);
  const { data, retry, reread } = useRead(ctx, () => ops.integrity(), []);
  const [health, setHealth] = useState<PaymentHealth | null>(null);
  const [healthProblem, setHealthProblem] = useState<string | null>(null);
  const [note, setNote] = useState<{ tone: "info" | "error"; text: ReactNode } | null>(null);
  const [busy, setBusy] = useState(false);

  async function checkHealth() {
    setHealthProblem(null);
    const r = await ops.health(); // asks Razorpay (cached): only on request, never on page load
    const o = outcomeOf(r);
    if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
    if (r.ok) setHealth(r.data);
    else setHealthProblem(readProblem(r));
  }

  async function resolve(c: Capture, body: Resolution) {
    if (busy) return false;
    setBusy(true);
    setNote(null);
    const params = captureApproval(c, body);
    const r = await guard(
      { action: "payment.capture.resolve", target: `payment:${c.payment_id}`, params },
      params,
      (g) => ops.resolve(c.payment_id, body, g),
      { always: true },
    );
    setBusy(false);
    const o = outcomeOf(r);
    if (o.kind === "signedOut" || o.kind === "passkey") {
      ctx.recheck();
      return false;
    }
    reread();
    if (o.kind === "done") {
      setNote({ tone: "info", text: `Recorded for ${c.payment_id}.` });
      return true;
    }
    setNote({ tone: "error", text: o.text });
    return false;
  }

  return (
    <section aria-label="Payments" className="space-y-4 text-sm">
      <div className="space-y-2">
        <Button size="sm" variant="secondary" onClick={() => void checkHealth()}>
          Check the payment account
        </Button>
        {healthProblem && <Alert tone="error">{healthProblem}</Alert>}
        {health && (
          <p>
            {health.account}: {health.configured ? "configured" : "not configured"} · {health.mode} mode ·{" "}
            {health.status} · checked {when(health.checked_at)}
          </p>
        )}
      </div>
      {retry}
      {data && (
        <>
          <p className={data.needs_attention ? "font-medium" : ""}>
            Integrity: {data.total} dispute or refund record(s), {data.attention} need attention.{" "}
            {Object.entries(data.accounting.counts)
              .map(([k, v]) => `${k.replace(/_/g, " ")}: ${v}`)
              .join(" · ")}
          </p>
          <p>
            Refunds Razorpay reports:{" "}
            <span
              className={
                data.refund_snapshots.counts.missing_refund_evidence ? "font-semibold text-destructive" : ""
              }
            >
              {data.refund_snapshots.counts.missing_refund_evidence ?? 0} not recorded by HyperChat
            </span>{" "}
            · {data.refund_snapshots.counts.pending_refunds ?? 0} pending ·{" "}
            {data.refund_snapshots.counts.snapshot_behind ?? 0} snapshot(s) behind ·{" "}
            {data.refund_snapshots.counts.consistent ?? 0} consistent ·{" "}
            {data.refund_snapshots.counts.no_snapshot ?? 0} without a snapshot
          </p>
          {data.items.filter((i) => i.attention).length > 0 && (
            <ul className="space-y-1">
              {data.items
                .filter((i) => i.attention)
                .map((i) => (
                  <li key={i.provider_ref}>
                    {i.kind} {i.provider_ref} · {i.status} · {money(i.amount_paise, i.currency)}
                    {i.streamer_slug ? ` · /${i.streamer_slug}` : ""} · {when(i.received_at)}
                  </li>
                ))}
            </ul>
          )}
          {panel}
          <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
          <section aria-labelledby="captures-heading" className="space-y-2">
            <h3 id="captures-heading" className="font-semibold">
              Captured without a donation ({data.captured_without_donation.length})
            </h3>
            <p className="text-muted-foreground">
              Money Razorpay captured for an order HyperChat has no donation for. Refund it by hand in the
              Razorpay dashboard, then record it here with your passkey; recording never refunds anything.
              Duplicate captures waiting for a refund are in the Refunds view.
            </p>
            <Alert>{CHECK_BEFORE_REFUND}</Alert>
            <ul className="space-y-3">
              {data.captured_without_donation.map((c) => (
                <CaptureRow
                  key={c.payment_id}
                  capture={c}
                  busy={busy}
                  onResolve={(body) => resolve(c, body)}
                />
              ))}
            </ul>
          </section>
        </>
      )}
    </section>
  );
}

function CaptureRow({
  capture: c,
  busy,
  onResolve,
}: {
  capture: Capture;
  busy: boolean;
  onResolve: (body: Resolution) => Promise<boolean>;
}) {
  const ids = { reason: useId(), refund: useId() };
  const [reason, setReason] = useState<Resolution["reason"]>("refunded");
  const [refund, setRefund] = useState("");
  const stripe = c.payment_id.startsWith("pi_");
  const valid = reason !== "refunded" || /^rfnd_[A-Za-z0-9]{1,40}$/.test(refund.trim());
  return (
    <li className="space-y-2 rounded-md border border-border p-3">
      <p>
        <span className="font-mono text-xs">{c.payment_id}</span> · {amountText(c.amount_paise, c.currency)} ·{" "}
        {c.code} · {when(c.created_at)}
      </p>
      <p className="text-muted-foreground">
        {c.provider} account {c.account ?? "not known"} · order {c.order_id ?? "not known"} · donation{" "}
        {c.imported_donation_id ?? "none recorded"} · signed refunds so far:{" "}
        {refundedText(c.refunded_paise, c.currency)}
      </p>
      {stripe ? (
        <p className="text-muted-foreground">A Stripe payment cannot be recorded here.</p>
      ) : (
        <form
          method="post"
          className="flex flex-wrap items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (!valid) return;
            void onResolve(reason === "refunded" ? { reason, refund_id: refund.trim() } : { reason });
          }}
        >
          <Select
            id={ids.reason}
            label="What happened"
            value={reason}
            onChange={(v) => setReason(v as Resolution["reason"])}
            options={[
              ["refunded", "Refunded by hand"],
              ["not_charged", "Never charged"],
              ["duplicate", "Duplicate"],
            ]}
          />
          {reason === "refunded" && (
            <div className="flex flex-col gap-1">
              <Label htmlFor={ids.refund}>Razorpay refund id (rfnd_…)</Label>
              <Input
                id={ids.refund}
                value={refund}
                maxLength={45}
                onChange={(e) => setRefund(e.target.value)}
              />
            </div>
          )}
          <Button type="submit" size="sm" variant="secondary" disabled={busy || !valid}>
            Record…
          </Button>
        </form>
      )}
    </li>
  );
}

/** An alert's context as text (ids and codes), without the delivery bookkeeping, as its Discord message does. */
export function contextText(context: Record<string, unknown> | null) {
  if (!context) return "";
  return Object.entries(context)
    .filter(([k, v]) => !k.startsWith("delivery_") && v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `${k.replace(/_/g, " ")}: ${typeof v === "object" ? JSON.stringify(v) : String(v)}`)
    .join(" · ");
}

function Select({
  id,
  label,
  value,
  onChange,
  options,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (value: string) => void;
  options: [string, string][];
}) {
  return (
    <div className="flex flex-col gap-1">
      <Label htmlFor={id}>{label}</Label>
      <select
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className="h-10 rounded-md border border-border bg-background px-3"
      >
        {options.map(([v, l]) => (
          <option key={v} value={v}>
            {l}
          </option>
        ))}
      </select>
    </div>
  );
}
