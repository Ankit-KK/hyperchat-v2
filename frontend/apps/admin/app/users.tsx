"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useEffect, useId, useState, type FormEvent, type ReactNode } from "react";
import {
  outcomeOf,
  readProblem,
  users,
  type AdminUser,
  type Ctx,
  type Role,
  type UserPatch,
} from "../lib/admin";
import { Retry, when } from "./applications";
import { useGuard } from "./approval";

/**
 * Accounts (phase 5d): search, and per account its role, active state, creator link, email, and signing it out
 * everywhere. Every change is asked first, saying what stops working and for whom, beside the exact values (a passkey
 * approval for admin.user.change and admin.user.email once enforcement is active), sent once and read back. The API
 * refuses changing your own role, state or email; those controls are not offered on your own account. Administrators
 * are added by invitation only (the API refuses turning an existing account into one), so that role is not offered.
 */
type Note = { tone: "info" | "error"; text: ReactNode } | null;
const ROLE: Record<string, string> = {
  streamer: "Creator account",
  user: "Plain account",
  admin: "Administrator",
};
const PAGE = 50;

export function Users({ ctx }: { ctx: Ctx }) {
  const [q, setQ] = useState("");
  const [search, setSearch] = useState("");
  const [role, setRole] = useState("");
  const [active, setActive] = useState("");
  const [offset, setOffset] = useState(0);
  const [list, setList] = useState<{ total: number; users: AdminUser[] } | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [asked, setAsked] = useState(0);
  const [note, setNote] = useState<Note>(null);
  const [busy, setBusy] = useState(false);
  const { guard, panel, cancel } = useGuard(ctx);
  /** Another account (or none): an approval still open for the previous one is declined, never sent to this one. */
  const pick = (id: string | null) => {
    cancel();
    setSelected(id);
  };
  const ids = { q: useId(), role: useId(), active: useId() };

  useEffect(() => {
    let live = true;
    void users.list(search, role, active, offset).then((r) => {
      if (!live) return;
      const o = outcomeOf(r);
      if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
      setFailed(readProblem(r));
      if (r.ok) setList(r.data);
    });
    return () => {
      live = false;
    };
  }, [search, role, active, offset, asked, ctx]);

  async function run<T>(send: () => Promise<ApiResult<T>>, done: (data: T) => string) {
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
    setAsked((n) => n + 1); // read back whatever the answer
    if (o.kind === "done" && r.ok) {
      setNote({ tone: "info", text: done(r.data) });
      return true;
    }
    setNote({ tone: "error", text: o.kind === "done" ? "Unexpected answer." : o.text });
    return false;
  }

  const current = list?.users.find((u) => u.id === selected) ?? null;
  return (
    <section aria-labelledby="users-heading" className="space-y-4">
      <h2 id="users-heading" className="text-lg font-semibold">
        Accounts
      </h2>
      <form
        method="post"
        className="flex flex-wrap items-end gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          setOffset(0);
          setSearch(q.trim());
        }}
      >
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.q}>Email or username</Label>
          <Input
            id={ids.q}
            value={q}
            maxLength={254}
            autoComplete="off"
            onChange={(e) => setQ(e.target.value)}
          />
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.role}>Kind</Label>
          <select
            id={ids.role}
            value={role}
            onChange={(e) => {
              setRole(e.target.value);
              setOffset(0);
            }}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            <option value="">Any</option>
            {Object.entries(ROLE).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.active}>State</Label>
          <select
            id={ids.active}
            value={active}
            onChange={(e) => {
              setActive(e.target.value);
              setOffset(0);
            }}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            <option value="">Any</option>
            <option value="true">Active</option>
            <option value="false">Deactivated</option>
          </select>
        </div>
        <Button type="submit" variant="secondary">
          Search
        </Button>
      </form>
      {panel}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
      {failed && <Retry text={failed} onRetry={() => setAsked((n) => n + 1)} />}
      {selected && current && (
        <UserPanel
          key={current.id}
          user={current}
          self={current.id === ctx.admin}
          busy={busy}
          onClose={() => pick(null)}
          change={(patch) => {
            const next = {
              role: patch.role ?? current.role,
              is_active: patch.is_active ?? current.is_active,
              streamer_id: "streamer_id" in patch ? (patch.streamer_id ?? null) : current.streamer_id,
            };
            return run(
              () =>
                guard(
                  { action: "admin.user.change", target: `user:${current.id}` },
                  next,
                  (g) => users.change(current.id, patch, g),
                  { who: current.email },
                ),
              (d) =>
                d.changed.length ? `Saved. ${d.sessions_revoked} session(s) were ended.` : "Nothing changed.",
            );
          }}
          email={(email) =>
            run(
              () =>
                guard(
                  { action: "admin.user.email", target: `user:${current.id}` },
                  { email: email.trim().toLowerCase() },
                  (g) => users.email(current.id, email, g),
                  { who: current.email },
                ),
              (d) =>
                d.changed
                  ? `Email changed. ${d.sessions_revoked} session(s) ended, ${d.identities_removed} Google link(s) removed.`
                  : "That is already the account's email: nothing changed.",
            )
          }
          signOut={() =>
            run(
              () =>
                guard(
                  { action: "user.sessions.revoke", target: `user:${current.id}` },
                  {},
                  () => users.revokeSessions(current.id),
                  {
                    passkey: false,
                    who:
                      current.id === ctx.admin
                        ? `your own account (${current.email}): you are signed out too`
                        : current.email,
                  },
                ),
              (d) => `${d.sessions_revoked} session(s) were ended.`,
            )
          }
        />
      )}
      {selected && list && !current && (
        <Alert>
          That account is no longer in this list.{" "}
          <Button size="sm" variant="secondary" onClick={() => pick(null)}>
            Close
          </Button>
        </Alert>
      )}
      {list && list.users.length === 0 && <p className="text-muted-foreground">No accounts found.</p>}
      {list && list.users.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {list.users.map((u) => (
            <li key={u.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
              <span>
                <span className="break-all font-medium">{u.email}</span>{" "}
                <span className="text-muted-foreground">
                  {ROLE[u.role] ?? u.role} · {u.is_active ? "active" : "deactivated"}
                  {u.locked ? " · locked" : ""}
                  {u.last_login_at ? ` · last sign-in ${when(u.last_login_at)}` : " · never signed in"}
                </span>
              </span>
              <Button
                size="sm"
                variant="secondary"
                aria-label={`Manage ${u.email}`}
                onClick={() => pick(u.id)}
              >
                Manage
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

function UserPanel({
  user: u,
  self,
  busy,
  onClose,
  change,
  email,
  signOut,
}: {
  user: AdminUser;
  self: boolean;
  busy: boolean;
  onClose: () => void;
  change: (patch: UserPatch) => Promise<boolean>;
  email: (email: string) => Promise<boolean>;
  signOut: () => Promise<boolean>;
}) {
  const ids = { role: useId(), creator: useId(), email: useId() };
  const [role, setRole] = useState<Role>(u.role === "user" ? "user" : "streamer");
  const [creator, setCreator] = useState("");
  const [address, setAddress] = useState("");
  return (
    <section
      aria-labelledby={`user-${u.id}`}
      className="space-y-4 rounded-md border border-border p-4 text-sm"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id={`user-${u.id}`} className="break-all font-semibold">
          {u.email}
        </h3>
        <Button size="sm" variant="secondary" onClick={onClose}>
          Close
        </Button>
      </div>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
        <dt className="text-muted-foreground">Kind</dt>
        <dd>{ROLE[u.role] ?? u.role}</dd>
        <dt className="text-muted-foreground">State</dt>
        <dd>
          {u.is_active ? "Active" : "Deactivated"}
          {u.locked ? " · locked after failed sign-ins" : ""}
          {u.has_password ? "" : " · no password (Google or invitation only)"}
        </dd>
        <dt className="text-muted-foreground">Creator</dt>
        <dd className="break-all">{u.streamer_id ?? "Not linked"}</dd>
        <dt className="text-muted-foreground">Account id</dt>
        <dd className="break-all font-mono text-xs">{u.id}</dd>
      </dl>
      {self ? (
        <p className="text-muted-foreground">
          This is your own account: its kind, state and email cannot be changed here.
        </p>
      ) : (
        <>
          {u.role !== "admin" && (
            <form
              method="post"
              className="flex flex-wrap items-end gap-2"
              onSubmit={(e: FormEvent) => {
                e.preventDefault();
                if (role !== u.role) void change({ role });
              }}
            >
              <div className="flex flex-col gap-1">
                <Label htmlFor={ids.role}>Kind</Label>
                <select
                  id={ids.role}
                  value={role}
                  onChange={(e) => setRole(e.target.value as Role)}
                  className="h-10 rounded-md border border-border bg-background px-3"
                >
                  <option value="streamer">Creator account</option>
                  <option value="user">Plain account</option>
                </select>
              </div>
              <Button type="submit" size="sm" variant="secondary" disabled={busy || role === u.role}>
                Change kind…
              </Button>
            </form>
          )}
          <p className="text-xs text-muted-foreground">Administrators are added by invitation only.</p>
          <Button
            size="sm"
            variant={u.is_active ? "destructive" : "secondary"}
            disabled={busy}
            onClick={() => void change({ is_active: !u.is_active })}
          >
            {u.is_active ? "Deactivate…" : "Reactivate…"}
          </Button>
          <form
            method="post"
            className="flex flex-wrap items-end gap-2"
            onSubmit={async (e: FormEvent) => {
              e.preventDefault();
              if (creator.trim() && (await change({ streamer_id: creator.trim() }))) setCreator("");
            }}
          >
            <div className="flex flex-col gap-1">
              <Label htmlFor={ids.creator}>Link to creator id</Label>
              <Input
                id={ids.creator}
                value={creator}
                maxLength={64}
                onChange={(e) => setCreator(e.target.value)}
              />
            </div>
            <Button type="submit" size="sm" variant="secondary" disabled={busy || !creator.trim()}>
              Link…
            </Button>
            {u.streamer_id && (
              <Button
                type="button"
                size="sm"
                variant="secondary"
                disabled={busy}
                onClick={() => void change({ streamer_id: null })}
              >
                Unlink…
              </Button>
            )}
          </form>
          <form
            method="post"
            className="flex flex-wrap items-end gap-2"
            onSubmit={async (e: FormEvent) => {
              e.preventDefault();
              if (address.trim() && (await email(address.trim()))) setAddress("");
            }}
          >
            <div className="flex flex-col gap-1">
              <Label htmlFor={ids.email}>New email</Label>
              <Input
                id={ids.email}
                type="email"
                value={address}
                maxLength={254}
                autoComplete="off"
                onChange={(e) => setAddress(e.target.value)}
              />
            </div>
            <Button type="submit" size="sm" variant="secondary" disabled={busy || !address.trim()}>
              Change email…
            </Button>
          </form>
        </>
      )}
      <Button size="sm" variant="secondary" disabled={busy} onClick={() => void signOut()}>
        Sign out everywhere…
      </Button>
    </section>
  );
}
