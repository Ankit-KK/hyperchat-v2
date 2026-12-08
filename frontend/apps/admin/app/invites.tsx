"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useEffect, useId, useState, type FormEvent, type ReactNode } from "react";
import { admin, outcomeOf, readProblem, type Ctx, type Invite } from "../lib/admin";
import { Retry, when } from "./applications";
import { SecretLink, useGuard } from "./approval";

/**
 * Account invitations: the open (or all) invitations, revoking one (asked first), and a new one (POST /auth/invites).
 * An administrator invitation, or one linked to a creator, needs a passkey approval of the exact email, role and
 * creator (admin.invite); a plain creator-account invitation does not. Every change re-reads the list.
 */
type Note = { tone: "info" | "error"; text: ReactNode } | null;
const ROLE: Record<string, string> = { streamer: "Creator account", admin: "Administrator" };
const STATE: Record<string, string> = {
  pending: "Open",
  accepted: "Accepted",
  revoked: "Revoked",
  expired: "Expired",
};

/**
 * backend/app/routers/admin.py list_invites: limit up to 200 and no offset, so the newest 200 are all it can return;
 * the screen asks for 200 and says so when they all come back.
 */
export const INVITE_LIST_CAP = 200;

export function Invites({ ctx }: { ctx: Ctx }) {
  const [status, setStatus] = useState<"pending" | "all">("pending");
  const [invites, setInvites] = useState<Invite[] | null>(null);
  const [note, setNote] = useState<Note>(null);
  const [busy, setBusy] = useState(false);
  const [link, setLink] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  const filter = useId();
  const [failed, setFailed] = useState<string | null>(null);
  const { guard, panel, active } = useGuard(ctx);

  useEffect(() => {
    let live = true;
    void admin.invites(status).then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      setFailed(readProblem(r));
      if (r.ok) setInvites(r.data.invites);
    });
    return () => {
      live = false;
    };
  }, [status, asked, ctx]);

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
    setAsked((n) => n + 1); // read again whatever the answer
    if (o.kind === "done") {
      if (r.ok && after) after(r.data);
      setNote({ tone: "info", text: done });
      return true;
    }
    setNote({ tone: "error", text: o.text });
    return false;
  }

  return (
    <section aria-labelledby="invites-heading" className="space-y-4">
      <h2 id="invites-heading" className="text-lg font-semibold">
        Invitations
      </h2>
      <NewInvite
        active={active}
        busy={busy}
        onSend={(body) =>
          run(
            () =>
              body.role === "admin" || body.streamer_id
                ? guard(
                    { action: "admin.invite", target: "invite" },
                    { ...body, email: body.email.toLowerCase() },
                    (g) => admin.createInvite(body, g),
                  )
                : admin.createInvite(body, null), // a plain creator-account invitation: never a passkey
            `Invitation sent to ${body.email}.`,
            (data) => data.accept_url && setLink(data.accept_url),
          )
        }
      />
      {panel}
      {failed && <Retry text={failed} onRetry={() => setAsked((n) => n + 1)} />}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {link && <SecretLink url={link} onDone={() => setLink(null)} />}
      <div className="flex flex-col gap-1">
        <Label htmlFor={filter}>Show</Label>
        <select
          id={filter}
          value={status}
          onChange={(e) => setStatus(e.target.value as "pending" | "all")}
          className="h-10 max-w-xs rounded-md border border-border bg-background px-3"
        >
          <option value="pending">Open invitations</option>
          <option value="all">All invitations</option>
        </select>
      </div>
      {invites && invites.length >= INVITE_LIST_CAP && (
        <Alert tone="info">
          Showing the newest {INVITE_LIST_CAP} invitations, the most the API returns. Older ones are not
          listed.
        </Alert>
      )}
      {invites && invites.length === 0 && <p className="text-muted-foreground">No invitations here.</p>}
      {invites && invites.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {invites.map((i) => (
            <InviteRow
              key={`${i.id}:${i.status}`}
              invite={i}
              busy={busy}
              onRevoke={() => run(() => admin.revokeInvite(i.id), "Invitation revoked.")}
            />
          ))}
        </ul>
      )}
    </section>
  );
}

function InviteRow({
  invite,
  busy,
  onRevoke,
}: {
  invite: Invite;
  busy: boolean;
  onRevoke: () => Promise<boolean>;
}) {
  const [confirming, setConfirming] = useState(false);
  return (
    <li className="space-y-1 px-3 py-2 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span>
          <span className="break-all font-medium">{invite.email}</span>{" "}
          <span className="text-muted-foreground">
            {ROLE[invite.role] ?? invite.role}
            {invite.streamer_id ? ` · creator ${invite.streamer_id}` : ""} ·{" "}
            {STATE[invite.status] ?? invite.status}
            {invite.status === "pending" ? ` · expires ${when(invite.expires_at)}` : ""}
          </span>
        </span>
        {invite.status === "pending" && !confirming && (
          <Button
            size="sm"
            variant="secondary"
            aria-label={`Revoke the invitation for ${invite.email}`}
            onClick={() => setConfirming(true)}
          >
            Revoke…
          </Button>
        )}
      </div>
      {confirming && (
        <div className="space-y-2">
          <p>Revoking stops this invitation link at once. {invite.email} would need a new invitation.</p>
          <div className="flex gap-2">
            <Button
              size="sm"
              variant="destructive"
              disabled={busy}
              onClick={() => {
                setConfirming(false);
                void onRevoke();
              }}
            >
              Revoke this invitation
            </Button>
            <Button size="sm" variant="secondary" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
          </div>
        </div>
      )}
    </li>
  );
}

function NewInvite({
  active,
  busy,
  onSend,
}: {
  active: boolean;
  busy: boolean;
  onSend: (body: { email: string; role: string; streamer_id: string | null }) => Promise<boolean>;
}) {
  const ids = { email: useId(), role: useId(), creator: useId() };
  const [role, setRole] = useState("streamer");
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const f = new FormData(form);
    const creator = String(f.get("streamer_id") ?? "").trim();
    const sent = await onSend({
      email: String(f.get("email") ?? "").trim(),
      role,
      streamer_id: role === "streamer" && creator ? creator : null,
    });
    if (sent) form.reset();
  }
  return (
    <form
      method="post"
      onSubmit={(e) => void submit(e)}
      className="space-y-3 rounded-md border border-border p-3"
      aria-labelledby={`${ids.email}-h`}
    >
      <h3 id={`${ids.email}-h`} className="font-semibold">
        Invite someone
      </h3>
      <div className="space-y-1">
        <Label htmlFor={ids.email}>Email</Label>
        <Input id={ids.email} name="email" type="email" autoComplete="off" required />
      </div>
      <div className="space-y-1">
        <Label htmlFor={ids.role}>Account</Label>
        <select
          id={ids.role}
          value={role}
          onChange={(e) => setRole(e.target.value)}
          className="h-10 w-full rounded-md border border-border bg-background px-3"
        >
          <option value="streamer">Creator account</option>
          <option value="admin">Administrator</option>
        </select>
      </div>
      {role === "streamer" && (
        <div className="space-y-1">
          <Label htmlFor={ids.creator}>Link to creator id (optional)</Label>
          <Input id={ids.creator} name="streamer_id" autoComplete="off" />
        </div>
      )}
      <p className="text-xs text-muted-foreground">
        An administrator invitation, or one linked to a creator,{" "}
        {active
          ? "is approved with your passkey first."
          : "is confirmed first (passkey approval is not switched on yet)."}
      </p>
      <Button type="submit" disabled={busy}>
        Send invitation…
      </Button>
    </form>
  );
}
