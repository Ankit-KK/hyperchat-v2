"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useEffect, useId, useState, type FormEvent, type ReactNode } from "react";
import {
  admin,
  outcomeOf,
  readProblem,
  type Application,
  type ApplicationDetail,
  type Ctx,
} from "../lib/admin";
import { SecretLink, useGuard } from "./approval";

/**
 * Creator applications: the review queue and one application at a time. Nothing is shown as done until the API's
 * answer is read back: every change re-reads the application and the list. The selected application lives in this
 * view's state only, never in the page URL; nothing here is logged or kept in browser storage.
 */
export type { Ctx };
type Note = { tone: "info" | "error"; text: ReactNode } | null;

const STATUSES: [string, string][] = [
  ["submitted", "Waiting for review"],
  ["legacy_unreviewed", "Older, not reviewed"],
  ["approved", "Approved"],
  ["rejected", "Rejected"],
  ["all", "All"],
];
export const STATUS_LABEL: Record<string, string> = Object.fromEntries(STATUSES);
export const when = (iso: string | null) =>
  iso ? new Date(iso).toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" }) : "";
const PAGE = 50;

export function Applications({ ctx }: { ctx: Ctx }) {
  const [status, setStatus] = useState("submitted");
  const [offset, setOffset] = useState(0);
  const [list, setList] = useState<{ applications: Application[]; total: number } | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  const filter = useId();

  useEffect(() => {
    let live = true;
    void admin.applications(status, offset).then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      if (!r.ok) return setProblem(readProblem(r));
      setProblem(null);
      setList(r.data);
    });
    return () => {
      live = false;
    };
  }, [status, offset, asked, ctx]);

  if (selected)
    return (
      <ApplicationView
        id={selected}
        ctx={ctx}
        onBack={() => setSelected(null)}
        onChanged={() => setAsked((n) => n + 1)}
      />
    );
  return (
    <section aria-labelledby="applications-heading" className="space-y-4">
      <h2 id="applications-heading" className="text-lg font-semibold">
        Applications
      </h2>
      <div className="flex flex-col gap-1">
        <Label htmlFor={filter}>Show</Label>
        <select
          id={filter}
          value={status}
          onChange={(e) => {
            setStatus(e.target.value);
            setOffset(0);
          }}
          className="h-10 max-w-xs rounded-md border border-border bg-background px-3"
        >
          {STATUSES.map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
      </div>
      {problem && <Retry text={problem} onRetry={() => setAsked((n) => n + 1)} />}
      {list && list.applications.length === 0 && (
        <p className="text-muted-foreground">No applications here.</p>
      )}
      {list && list.applications.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {list.applications.map((a) => (
            <li key={a.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
              <span>
                <span className="font-medium">{a.name}</span>{" "}
                <span className="text-muted-foreground">
                  {a.email} · {when(a.created_at)} · {STATUS_LABEL[a.review_status] ?? a.review_status}
                </span>
              </span>
              <Button
                size="sm"
                variant="secondary"
                aria-label={`Open ${a.name}'s application`}
                onClick={() => setSelected(a.id)}
              >
                Open
              </Button>
            </li>
          ))}
        </ul>
      )}
      {list && list.total > PAGE && (
        <div className="flex items-center gap-2 text-sm">
          <Button
            size="sm"
            variant="secondary"
            disabled={offset === 0}
            onClick={() => setOffset((o) => Math.max(0, o - PAGE))}
          >
            Previous
          </Button>
          <span>
            {offset + 1}-{Math.min(offset + PAGE, list.total)} of {list.total}
          </span>
          <Button
            size="sm"
            variant="secondary"
            disabled={offset + PAGE >= list.total}
            onClick={() => setOffset((o) => o + PAGE)}
          >
            Next
          </Button>
        </div>
      )}
    </section>
  );
}

function ApplicationView({
  id,
  ctx,
  onBack,
  onChanged,
}: {
  id: string;
  ctx: Ctx;
  onBack: () => void;
  onChanged: () => void;
}) {
  const [detail, setDetail] = useState<ApplicationDetail | null>(null);
  const [note, setNote] = useState<Note>(null);
  const [busy, setBusy] = useState(false);
  const [link, setLink] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  const [failed, setFailed] = useState<string | null>(null);
  const { guard, panel, active } = useGuard(ctx);

  useEffect(() => {
    let live = true;
    void admin.application(id).then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      setFailed(readProblem(r));
      if (r.ok) setDetail(r.data);
    });
    return () => {
      live = false;
    };
  }, [id, asked, ctx]);

  /** One change at a time; the application and the list are read again whatever the answer (no optimistic state). */
  async function run<T>(send: () => Promise<ApiResult<T>>, done: string, after?: (data: T) => void) {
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
    setAsked((n) => n + 1);
    onChanged();
    if (o.kind === "done") {
      if (r.ok && after) after(r.data);
      setNote({ tone: "info", text: done });
      return true;
    }
    setNote({ tone: "error", text: o.text });
    return false;
  }
  const target = `application:${id}`;

  if (!detail)
    return (
      <div className="space-y-3">
        <Button size="sm" variant="secondary" onClick={onBack}>
          Back to the list
        </Button>
        {failed ? (
          <Retry text={failed} onRetry={() => setAsked((n) => n + 1)} />
        ) : note ? (
          <Alert tone={note.tone}>{note.text}</Alert>
        ) : (
          <p className="text-muted-foreground">Loading…</p>
        )}
      </div>
    );
  const a = detail.application;
  const reviewable = a.review_status === "submitted" || a.review_status === "legacy_unreviewed";
  return (
    <section aria-labelledby="application-heading" className="space-y-5">
      <Button size="sm" variant="secondary" onClick={onBack}>
        Back to the list
      </Button>
      <h2 id="application-heading" className="text-lg font-semibold">
        {a.name}
      </h2>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt className="text-muted-foreground">Status</dt>
        <dd>{STATUS_LABEL[a.review_status] ?? a.review_status}</dd>
        <dt className="text-muted-foreground">Email</dt>
        <dd className="break-all">{a.email}</dd>
        <dt className="text-muted-foreground">Mobile</dt>
        <dd>{a.mobile_number ?? "—"}</dd>
        <dt className="text-muted-foreground">YouTube</dt>
        <dd className="break-all">{a.youtube_channel ?? "—"}</dd>
        <dt className="text-muted-foreground">Instagram</dt>
        <dd className="break-all">{a.instagram_handle ?? "—"}</dd>
        <dt className="text-muted-foreground">Applied</dt>
        <dd>{when(a.created_at)}</dd>
        {a.rejection_reason && (
          <>
            <dt className="text-muted-foreground">Rejected because</dt>
            <dd>{a.rejection_reason}</dd>
          </>
        )}
        {detail.invite && (
          <>
            <dt className="text-muted-foreground">Invitation</dt>
            <dd>
              {detail.invite.accepted_at
                ? `Accepted ${when(detail.invite.accepted_at)}`
                : detail.invite.revoked_at
                  ? `Revoked ${when(detail.invite.revoked_at)}`
                  : `Sent, expires ${when(detail.invite.expires_at)}`}
              {detail.invite_delivery.last_failure &&
                ` · last delivery failed: ${detail.invite_delivery.last_failure}`}
            </dd>
          </>
        )}
      </dl>
      {panel}
      {failed && <Retry text={failed} onRetry={() => setAsked((n) => n + 1)} />}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {link && <SecretLink url={link} onDone={() => setLink(null)} />}
      {reviewable && (
        <>
          <ApproveForm
            application={a}
            active={active}
            busy={busy}
            onSend={(body) =>
              run(
                () =>
                  guard(
                    { action: "application.approve", target },
                    { ...body, razorpay_account: "primary", email: a.email.trim().toLowerCase() },
                    (g) => admin.approve(id, body, g),
                  ),
                "Approved. The creator was created, not live yet.",
              )
            }
          />
          <TextForm
            title="Reject"
            max={500}
            label="Reason (the applicant may be told)"
            action="Reject"
            required
            busy={busy}
            onSend={(reason) => run(() => admin.reject(id, reason), "Rejected.")}
          />
        </>
      )}
      {a.review_status === "rejected" && (
        <TextForm
          title="Reopen"
          label="Note (optional)"
          action="Reopen for review"
          busy={busy}
          onSend={(text) =>
            run(
              () =>
                guard({ action: "application.reopen", target }, {}, (g) => admin.reopen(id, text || null, g)),
              "Reopened.",
            )
          }
        />
      )}
      {a.review_status === "approved" && !detail.invite?.accepted_at && (
        <InviteButton
          email={a.email}
          again={!!detail.invite && !detail.invite.revoked_at}
          busy={busy}
          onSend={() =>
            run(
              () => admin.invite(id, null), // Q3: never a passkey, in any state
              "Invitation sent to the applicant.",
              (data) => data.accept_url && setLink(data.accept_url),
            )
          }
        />
      )}
      <TextForm
        title="Internal note"
        label="Note (admins only; never shown to the applicant)"
        action="Add note"
        required
        busy={busy}
        onSend={(text) => run(() => admin.note(id, text), "Note added.")}
      />
      <section aria-labelledby="history-heading" className="space-y-2">
        <h3 id="history-heading" className="font-semibold">
          History
        </h3>
        {detail.events.length === 0 ? (
          <p className="text-sm text-muted-foreground">Nothing yet.</p>
        ) : (
          <ul className="space-y-1 text-sm">
            {detail.events.map((e, i) => (
              <li key={i}>
                {when(e.created_at)} · {e.action}
                {e.actor_user_id ? "" : " (automatic)"}
                {e.note ? `: ${e.note}` : ""}
              </li>
            ))}
          </ul>
        )}
      </section>
    </section>
  );
}

function ApproveForm({
  application,
  active,
  busy,
  onSend,
}: {
  application: Application;
  active: boolean;
  busy: boolean;
  onSend: (body: {
    slug: string;
    name: string;
    order_prefix?: string;
    brand_color?: string;
  }) => Promise<boolean>;
}) {
  const ids = { slug: useId(), name: useId(), prefix: useId(), colour: useId() };
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const f = new FormData(event.currentTarget);
    const text = (k: string) => String(f.get(k) ?? "").trim();
    await onSend({
      slug: text("slug"),
      name: text("name"),

      ...(text("order_prefix") ? { order_prefix: text("order_prefix") } : {}),
      ...(text("brand_color") ? { brand_color: text("brand_color") } : {}),
    });
  }
  return (
    <form
      method="post"
      onSubmit={(e) => void submit(e)}
      className="space-y-3 rounded-md border border-border p-3"
      aria-labelledby={`${ids.slug}-h`}
    >
      <h3 id={`${ids.slug}-h`} className="font-semibold">
        Approve
      </h3>
      <p className="text-sm text-muted-foreground">
        Creates the creator, not live until it is activated.{" "}
        {active
          ? "Your passkey approves the exact values first."
          : "You confirm the exact values first (passkey approval is not switched on yet)."}
      </p>
      <Field id={ids.slug} name="slug" label="Page address (slug)" required />
      <Field id={ids.name} name="name" label="Creator name" defaultValue={application.name} required />
      <p className="text-xs text-muted-foreground">Paid into the "primary" payment account.</p>
      <Field id={ids.prefix} name="order_prefix" label="Order prefix (optional)" />
      <Field id={ids.colour} name="brand_color" label="Accent colour, #RRGGBB (optional)" />
      <Button type="submit" disabled={busy}>
        Approve…
      </Button>
    </form>
  );
}

function Field({
  id,
  label,
  ...props
}: {
  id: string;
  label: string;
  name: string;
  required?: boolean;
  defaultValue?: string;
}) {
  return (
    <div className="space-y-1">
      <Label htmlFor={id}>{label}</Label>
      <Input id={id} {...props} />
    </div>
  );
}

function TextForm({
  title,
  label,
  action,
  required,
  max = 2000,
  busy,
  onSend,
}: {
  title: string;
  label: string;
  action: string;
  required?: boolean;
  /** The API's own limit for this text (ApplicationReject.reason: 500; notes: 2000). */
  max?: number;
  busy: boolean;
  onSend: (text: string) => Promise<boolean>;
}) {
  const id = useId();
  const [text, setText] = useState("");
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (required && !text.trim()) return;
    if (await onSend(text.trim())) setText("");
  }
  return (
    <form method="post" onSubmit={(e) => void submit(e)} className="space-y-2" aria-labelledby={`${id}-h`}>
      <h3 id={`${id}-h`} className="font-semibold">
        {title}
      </h3>
      <Label htmlFor={id}>{label}</Label>
      <textarea
        id={id}
        value={text}
        onChange={(e) => setText(e.target.value)}
        maxLength={max}
        rows={2}
        className="w-full rounded-md border border-border bg-background p-2 text-sm"
      />
      <Button type="submit" size="sm" variant="secondary" disabled={busy || (required && !text.trim())}>
        {action}
      </Button>
    </form>
  );
}

function InviteButton({
  email,
  again,
  busy,
  onSend,
}: {
  email: string;
  again: boolean;
  busy: boolean;
  onSend: () => Promise<boolean>;
}) {
  const [confirming, setConfirming] = useState(false);
  if (again && !confirming)
    return (
      <Button variant="secondary" disabled={busy} onClick={() => setConfirming(true)}>
        Send the invitation again…
      </Button>
    );
  return (
    <div className="space-y-2">
      {again && (
        <p className="text-sm">Sending it again to {email} stops the earlier invitation link from working.</p>
      )}
      <div className="flex gap-2">
        <Button
          disabled={busy}
          onClick={() => {
            setConfirming(false);
            void onSend();
          }}
        >
          {again ? `Send it again to ${email}` : `Send the account invitation to ${email}`}
        </Button>
        {again && (
          <Button variant="secondary" disabled={busy} onClick={() => setConfirming(false)}>
            Cancel
          </Button>
        )}
      </div>
    </div>
  );
}

/** A failed read: what went wrong, and a retry the administrator presses (nothing is retried by itself). */
export function Retry({ text, onRetry }: { text: string; onRetry: () => void }) {
  return (
    <div className="space-y-2">
      <Alert tone="error">{text}</Alert>
      <Button size="sm" variant="secondary" onClick={onRetry}>
        Try again
      </Button>
    </div>
  );
}
