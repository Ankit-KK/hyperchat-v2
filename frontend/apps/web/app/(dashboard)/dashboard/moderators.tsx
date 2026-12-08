"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useId, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { creatorApi, type CreatorRef, type Moderator, type ModeratorPermissions } from "./creator-api";
import { when } from "./interactions";

/** What a moderator may do from Telegram or Discord (backend ModeratorPermissionsPatch); the API enforces it. */
const PERMISSIONS: [keyof ModeratorPermissions & keyof Moderator, string][] = [
  ["can_approve", "Approve"],
  ["can_reject", "Reject"],
  ["can_hide_message", "Hide messages"],
  ["can_ban", "Ban donors"],
  ["can_replay", "Replay"],
];
const ROLES: [string, string][] = [
  ["moderator", "Moderator"],
  ["viewer", "Viewer"],
  ["owner", "Owner"],
];

/** The creator's moderators (Telegram / Discord identities; moderators have no web access). */
export function Moderators({ creator }: { creator: CreatorRef }) {
  const [list, setList] = useState<Moderator[] | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  const [asked, setAsked] = useState(0);
  const reload = () => setAsked((n) => n + 1);

  useEffect(() => {
    let live = true;
    void creatorApi.moderators(creator.id).then((r) => {
      if (!live) return;
      if (!r.ok) return setProblem(failure(r));
      setProblem(null);
      setList(r.data.moderators);
    });
    return () => {
      live = false;
    };
  }, [creator.id, asked]);

  return (
    <section aria-labelledby="moderators-heading" className="space-y-3">
      <h2 id="moderators-heading" className="text-lg font-semibold">
        Moderators
      </h2>
      <p className="text-sm text-muted-foreground">
        Moderators act from Telegram or Discord, with the permissions you give them here.
      </p>
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
      {list && list.length === 0 && <p className="text-muted-foreground">No moderators yet.</p>}
      {list && list.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {list.map((m) => (
            <ModeratorRow
              key={`${m.moderator_id}:${m.is_active}:${m.role}`}
              creator={creator}
              moderator={m}
              onChanged={reload}
            />
          ))}
        </ul>
      )}
      <AddModerator creator={creator} onAdded={reload} />
    </section>
  );
}

function ModeratorRow({
  creator,
  moderator,
  onChanged,
}: {
  creator: CreatorRef;
  moderator: Moderator;
  onChanged: () => void;
}) {
  const role = useId();
  const [current, setCurrent] = useState(moderator);
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState<null | "remove" | "owner">(null);
  const [outcome, setOutcome] = useState<Outcome>(null);

  /** One change per request: the API applies only the fields sent, and answers with the moderator as stored. */
  async function change(patch: ModeratorPermissions) {
    if (busy) return;
    setBusy(true);
    setOutcome(null);
    const r = await creatorApi.updateModerator(creator.id, current.moderator_id, patch);
    setBusy(false);
    setConfirm(null);
    if (!r.ok) return setOutcome(failure(r));
    setCurrent(r.data.moderator);
  }

  async function remove() {
    if (busy) return;
    setBusy(true);
    const r = await creatorApi.removeModerator(creator.id, current.moderator_id);
    setBusy(false);
    setConfirm(null);
    if (!r.ok) return setOutcome(failure(r));
    setCurrent(r.data.moderator); // shown as removed at once, as the API now has it
    onChanged();
  }

  function pickRole(next: string) {
    if (next === "owner") return setConfirm("owner"); // every permission: asked first
    void change({ role: next as ModeratorPermissions["role"] });
  }

  return (
    <li className="space-y-2 px-4 py-3 text-sm">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-medium">
          {current.mod_name}
          {!current.is_active && <span className="ml-2 text-xs text-muted-foreground">(removed)</span>}
        </span>
        <span className="text-xs text-muted-foreground">
          {[
            current.telegram_user_id && `Telegram ${current.telegram_user_id}`,
            current.discord_user_id && `Discord ${current.discord_user_id}`,
          ]
            .filter(Boolean)
            .join(" · ")}
          {current.last_action_at ? ` · last action ${when(current.last_action_at)}` : ""}
        </span>
      </div>
      {current.is_active && (
        <fieldset disabled={busy} className="flex flex-wrap items-center gap-x-4 gap-y-2">
          <legend className="sr-only">Permissions of {current.mod_name}</legend>
          <label htmlFor={role} className="sr-only">
            Role of {current.mod_name}
          </label>
          <select
            id={role}
            value={current.role}
            onChange={(e) => pickRole(e.target.value)}
            className="h-8 rounded-md border border-border bg-background px-2"
          >
            {!ROLES.some(([v]) => v === current.role) && <option value={current.role}>{current.role}</option>}
            {ROLES.map(([v, label]) => (
              <option key={v} value={v}>
                {label}
              </option>
            ))}
          </select>
          {/* backend/app/bots/permissions.py: the role decides for owner (everything) and viewer (nothing). */}
          {current.role === "moderator" ? (
            PERMISSIONS.map(([key, label]) => (
              <label key={key} className="flex items-center gap-1">
                <input
                  type="checkbox"
                  checked={current[key] === true}
                  onChange={(e) => void change({ [key]: e.target.checked })}
                />
                {label}
              </label>
            ))
          ) : (
            <span className="text-muted-foreground">
              {current.role === "owner" ? "All permissions" : current.role === "viewer" ? "View only" : ""}
            </span>
          )}
        </fieldset>
      )}
      {confirm === "owner" && (
        <div className="space-y-2 rounded-md border border-border p-3">
          <p>
            As an owner, {current.mod_name} can approve, reject, hide messages, ban donors and replay from
            Telegram or Discord, whatever the boxes said before.
          </p>
          <div className="flex gap-2">
            <Button type="button" size="sm" disabled={busy} onClick={() => void change({ role: "owner" })}>
              Make {current.mod_name} an owner
            </Button>
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => setConfirm(null)}
            >
              Cancel
            </Button>
          </div>
        </div>
      )}
      {current.is_active &&
        (confirm === "remove" ? (
          <div className="flex gap-2">
            <Button
              type="button"
              size="sm"
              variant="destructive"
              disabled={busy}
              onClick={() => void remove()}
            >
              Remove {current.mod_name}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => setConfirm(null)}
            >
              Cancel
            </Button>
          </div>
        ) : (
          confirm === null && (
            <Button type="button" size="sm" variant="secondary" onClick={() => setConfirm("remove")}>
              Remove…
            </Button>
          )
        ))}
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
    </li>
  );
}

function AddModerator({ creator, onAdded }: { creator: CreatorRef; onAdded: () => void }) {
  const ids = { name: useId(), telegram: useId(), discord: useId() };
  const [outcome, setOutcome] = useState<Outcome>(null);
  const [busy, setBusy] = useState(false);

  async function add(event: React.FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const form = event.currentTarget;
    const data = new FormData(form);
    const value = (k: string) => String(data.get(k) ?? "").trim();
    const telegram = value("telegram");
    const discord = value("discord");
    if (!telegram && !discord) {
      return setOutcome({ tone: "error", text: "Enter a Telegram or a Discord ID." });
    }
    setBusy(true);
    setOutcome(null);
    const r = await creatorApi.addModerator(creator.id, {
      mod_name: value("name"),
      ...(telegram ? { telegram_user_id: telegram } : {}),
      ...(discord ? { discord_user_id: discord } : {}),
    });
    setBusy(false);
    if (!r.ok) return setOutcome(failure(r));
    form.reset();
    setOutcome({ tone: "info", text: `${r.data.mod_name} added.` });
    onAdded();
  }

  const input = "h-10 w-full rounded-md border border-border bg-background px-3";
  return (
    <form
      method="post"
      onSubmit={(e) => void add(e)}
      className="space-y-3 rounded-md border border-border p-4"
    >
      <h3 className="font-semibold">Add a moderator</h3>
      <div className="grid gap-3 sm:grid-cols-3">
        <div className="flex flex-col gap-1">
          <label htmlFor={ids.name} className="text-sm font-medium">
            Name
          </label>
          <input id={ids.name} name="name" required maxLength={100} className={input} />
        </div>
        <div className="flex flex-col gap-1">
          <label htmlFor={ids.telegram} className="text-sm font-medium">
            Telegram user ID
          </label>
          <input id={ids.telegram} name="telegram" maxLength={64} className={input} />
        </div>
        <div className="flex flex-col gap-1">
          <label htmlFor={ids.discord} className="text-sm font-medium">
            Discord user ID
          </label>
          <input id={ids.discord} name="discord" maxLength={64} className={input} />
        </div>
      </div>
      <Button type="submit" variant="secondary" disabled={busy} aria-busy={busy}>
        Add moderator
      </Button>
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
    </form>
  );
}
