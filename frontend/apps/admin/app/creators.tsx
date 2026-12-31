"use client";

import type { ApiResult } from "@hyperchat/api-client";
import { Alert, Button, Input, Label } from "@hyperchat/ui";
import { useId, useRef, useState, type FormEvent, type ReactNode } from "react";
import {
  creators,
  oneLine,
  outcomeOf,
  users,
  type Account,
  type Classification,
  type Creator,
  type Ctx,
  type DonationBlock,
  type ListedCreator,
} from "../lib/admin";
import { sha256Hex } from "../lib/canonical";
import { feeBody, percentOf, type FeeBody } from "../lib/fee";
import { when } from "./applications";
import { Pager, useList } from "./paging";
import { useGuard } from "./approval";

/**
 * Creators (phase 5c): search, create, and per creator: activate, suspend, reactivate, owner, Custom Soundboard. Every
 * change is asked first in plain words with its exact values (a passkey approval once enforcement is active), sent once,
 * then the list is read again: nothing is shown as done before the API's answer is read back.
 */
type Note = { tone: "info" | "error"; text: ReactNode } | null;
const STATUS: Record<string, string> = {
  pending: "Pending (not live)",
  active: "Live",
  suspended: "Suspended",
  rejected: "Rejected",
};
/** The mark for the public figures (migration 0110). */
const CLASSIFIED = { real: "Real", test: "Test", unclassified: "Not classified" };
const MOST = 100; // creators in one classification: the API's limit
/** creator_donation_block codes (migration 0023), in words. */
const BLOCK: Record<string, string> = {
  not_found: "it cannot be found",
  not_active: "it is not live",
  restricted: "it has an open KYC restriction",
  no_owner: "it has no owner yet",
  kyc_required: "its owner has no approved identity verification",
};
const blockText = (block: DonationBlock | undefined) =>
  block ? ` It cannot take new donations yet: ${BLOCK[block] ?? block}.` : "";

export function Creators({ ctx }: { ctx: Ctx }) {
  const [q, setQ] = useState("");
  const [search, setSearch] = useState("");
  const [status, setStatus] = useState("");
  const [classification, setClassification] = useState("");
  const [chosen, setChosen] = useState<ListedCreator[]>([]); // to classify; kept across pages and searches
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState<string | null>(null);
  const [note, setNote] = useState<Note>(null);
  const [busy, setBusy] = useState(false);
  const { guard, panel, cancel, active } = useGuard(ctx);
  /** Another creator (or none): an approval still open for the previous one is declined, never sent to this one. */
  const picks = useRef(0);
  const pick = (id: string | null) => {
    picks.current++;
    cancel();
    setSelected(id);
  };
  const ids = { q: useId(), status: useId(), classification: useId() };
  /** The list changed: an approval still open for the earlier one is declined. */
  const choose = (next: ListedCreator[]) => {
    cancel();
    setChosen(next);
  };

  const {
    data: list,
    shownOffset,
    reread,
    retry,
  } = useList<{ total: number; creators: ListedCreator[] }>(
    ctx,
    () => creators.list(search, status, offset, classification),
    [search, status, classification],
    offset,
  );

  /** The new owner by its id, before anything is asked: a refusal unless exactly that account can be named and used. */
  async function newOwner(id: string): Promise<ApiResult<Account>> {
    const picked = picks.current;
    const stop = (error: string): ApiResult<Account> => ({
      ok: false,
      error: { kind: "http", status: 409, error, code: null },
    });
    const r = await users.one(id);
    if (!r.ok && ["signedOut", "passkey"].includes(outcomeOf(r).kind)) return r;
    if (picks.current !== picked) return stop("The change was not confirmed.");
    if (!r.ok || r.data.user.id !== id)
      return stop("The account with exactly this id could not be read, so nothing was asked or sent.");
    if (!r.data.user.is_active)
      return stop(
        `The account ${r.data.user.email} is deactivated, so it cannot own a creator. Nothing was sent.`,
      );
    return { ...r, data: r.data.user };
  }

  /** One change at a time; the list is read again whatever the answer. */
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
    reread();
    if (o.kind === "done" && r.ok) {
      setNote({ tone: "info", text: done(r.data) });
      return true;
    }
    setNote({ tone: "error", text: o.kind === "done" ? "Unexpected answer." : o.text });
    return false;
  }

  const current = list?.creators.find((c) => c.id === selected) ?? null;
  return (
    <section aria-labelledby="creators-heading" className="space-y-4">
      <h2 id="creators-heading" className="text-lg font-semibold">
        Creators
      </h2>
      <NewCreator
        active={active}
        busy={busy}
        onSend={(body) =>
          run(
            () =>
              guard(
                { action: "creator.create", target: "creator:new" },
                {
                  slug: body.slug.toLowerCase(),
                  name: body.name.replace(/\s+/g, " "),
                  razorpay_account: "primary",
                },
                (g) => creators.create(body, g),
              ),
            (d) => `Created "${d.creator.name}" at /${d.creator.slug}: pending, not live, no owner yet.`,
          )
        }
      />
      {panel}
      <div aria-live="polite">{note && <Alert tone={note.tone}>{note.text}</Alert>}</div>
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
          <Label htmlFor={ids.q}>Name or address</Label>
          <Input id={ids.q} value={q} maxLength={200} onChange={(e) => setQ(e.target.value)} />
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.status}>Status</Label>
          <select
            id={ids.status}
            value={status}
            onChange={(e) => {
              setStatus(e.target.value);
              setOffset(0);
            }}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            <option value="">Any</option>
            {Object.entries(STATUS).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.classification}>Public statistics</Label>
          <select
            id={ids.classification}
            value={classification}
            onChange={(e) => {
              setClassification(e.target.value);
              setOffset(0);
            }}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            <option value="">Any</option>
            {Object.entries(CLASSIFIED).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <Button type="submit" variant="secondary">
          Search
        </Button>
      </form>
      {chosen.length > 0 && (
        <Classify
          chosen={chosen}
          busy={busy}
          onRemove={(id) => choose(id === null ? [] : chosen.filter((c) => c.id !== id))}
          onSend={async (value, reason) => {
            const list = chosen.map((c) => c.id).sort();
            const target = `creators:${await sha256Hex(list.join(","))}`; // the API must ask for exactly this list
            const sent = await run(
              () =>
                guard(
                  { action: "creator.classify", target },
                  { classification: value, creators: list.length },
                  (g) => creators.classify({ creator_ids: list, classification: value, reason }, g),
                  { who: chosen.map((c) => `"${c.name}" (/${c.slug})`).join(", "), always: true },
                ),
              (d) => `Marked ${d.creator_ids.length} creator(s) as ${d.classification}.`,
            );
            if (sent) setChosen([]);
          }}
        />
      )}
      {retry}
      {selected && current && (
        <CreatorPanel
          key={current.id}
          creator={current}
          busy={busy}
          onClose={() => pick(null)}
          act={(expect, preview, send, done, { ownerId, ...options }) =>
            run(async () => {
              const owner = ownerId === undefined ? undefined : await newOwner(ownerId);
              if (owner && !owner.ok) return owner;
              return guard({ ...expect, target: `creator:${current.id}` }, preview, send, {
                ...options,
                owner: owner?.data,
              });
            }, done)
          }
        />
      )}
      {selected && list && !current && (
        <Alert>
          That creator is no longer in this list (its status changed or the search moved on).{" "}
          <Button size="sm" variant="secondary" onClick={() => pick(null)}>
            Close
          </Button>
        </Alert>
      )}
      {list && list.creators.length === 0 && <p className="text-muted-foreground">No creators found.</p>}
      {list && list.creators.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {list.creators.map((c) => (
            <li key={c.id} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
              <span className="flex items-center gap-2">
                <input
                  type="checkbox"
                  aria-label={`Choose ${c.name} to classify`}
                  checked={chosen.some((x) => x.id === c.id)}
                  disabled={busy || (chosen.length >= MOST && !chosen.some((x) => x.id === c.id))}
                  onChange={(e) =>
                    choose(e.target.checked ? [...chosen, c] : chosen.filter((x) => x.id !== c.id))
                  }
                />
                <span>
                  <span className="font-medium">{c.name}</span>{" "}
                  <span className="text-muted-foreground">
                    /{c.slug} · {STATUS[c.status] ?? c.status} · {c.claimed ? "has an owner" : "no owner"} ·{" "}
                    {CLASSIFIED[c.classification ?? "unclassified"]}
                  </span>
                </span>
              </span>
              <Button
                size="sm"
                variant="secondary"
                aria-label={`Manage ${c.name}`}
                onClick={() => pick(c.id)}
              >
                Manage
              </Button>
            </li>
          ))}
        </ul>
      )}
      {list && (
        <Pager offset={shownOffset} count={list.creators.length} total={list.total} onPage={setOffset} />
      )}
    </section>
  );
}

/** The chosen creators, every one shown by name, and the one value and reason they all get. */
function Classify({
  chosen,
  busy,
  onRemove,
  onSend,
}: {
  chosen: ListedCreator[];
  busy: boolean;
  onRemove: (id: string | null) => void;
  onSend: (value: Classification, reason: string) => Promise<void>;
}) {
  const id = useId();
  const [reason, setReason] = useState("");
  return (
    <section
      aria-labelledby={`${id}-heading`}
      className="space-y-3 rounded-md border border-border p-4 text-sm"
    >
      <h3 id={`${id}-heading`} className="font-semibold">
        Classify {chosen.length} creator(s) (at most {MOST})
      </h3>
      <p className="text-muted-foreground">
        Only for the public statistics and the financial reports. Your passkey approves exactly this list and
        value; all are marked, or none.
      </p>
      <ul className="divide-y divide-border">
        {chosen.map((c) => (
          <li key={c.id} className="flex items-center justify-between gap-2 py-1">
            <span>
              {c.name}{" "}
              <span className="text-muted-foreground">
                /{c.slug} · {CLASSIFIED[c.classification ?? "unclassified"]}
              </span>
            </span>
            <Button
              size="sm"
              variant="secondary"
              disabled={busy}
              aria-label={`Remove ${c.name} from the list`}
              onClick={() => onRemove(c.id)}
            >
              Remove
            </Button>
          </li>
        ))}
      </ul>
      <div className="flex flex-col gap-1">
        <Label htmlFor={id}>Why they are real or a test (required)</Label>
        <Input id={id} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
      </div>
      <div className="flex flex-wrap gap-2">
        {(["real", "test"] as const).map((value) => (
          <Button
            key={value}
            size="sm"
            disabled={busy || !reason.trim()}
            onClick={() => void onSend(value, reason.trim())}
          >
            Mark as {value}…
          </Button>
        ))}
        <Button size="sm" variant="secondary" disabled={busy} onClick={() => onRemove(null)}>
          Clear the list
        </Button>
      </div>
    </section>
  );
}

type Act = <T>(
  expect: { action: string; params?: Record<string, unknown> },
  preview: Record<string, unknown>,
  send: (grant: string | null) => Promise<ApiResult<T>>,
  done: (data: T) => string,
  /** `ownerId`: the new owner's account id, read first and named in the approval. */
  options: { passkey?: boolean; who: string; always?: boolean; ownerId?: string },
) => Promise<boolean>;

function CreatorPanel({
  creator: c,
  busy,
  onClose,
  act,
}: {
  creator: Creator;
  busy: boolean;
  onClose: () => void;
  act: Act;
}) {
  const who = `"${c.name}" (/${c.slug})`;
  const status = (
    action: "activate" | "suspend" | "reactivate",
    expected: "pending" | "active" | "suspended",
    reason: string | null,
    verb: string,
  ) =>
    act(
      { action: `creator.${action}` },
      action === "suspend" ? { expected_status: expected, reason } : { expected_status: expected },
      (g) => creators.status(c.id, action, { expected_status: expected, reason }, g),
      (d) => `${c.name} is ${verb}.${blockText(d.donation_block)}`,
      { passkey: action !== "suspend", who },
    );
  return (
    <section aria-labelledby={`creator-${c.id}`} className="space-y-4 rounded-md border border-border p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 id={`creator-${c.id}`} className="font-semibold">
          {c.name} <span className="font-normal text-muted-foreground">/{c.slug}</span>
        </h3>
        <Button size="sm" variant="secondary" onClick={onClose}>
          Close
        </Button>
      </div>
      <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
        <dt className="text-muted-foreground">Status</dt>
        <dd>{STATUS[c.status] ?? c.status}</dd>
        <dt className="text-muted-foreground">Owner</dt>
        <dd>{c.claimed ? "Has an owner" : "No owner yet"}</dd>
        <dt className="text-muted-foreground">Payment account</dt>
        <dd>
          {c.razorpay_account} · order prefix {c.order_prefix}
        </dd>
        <dt className="text-muted-foreground">Created</dt>
        <dd>{when(c.created_at)}</dd>
      </dl>
      <div className="flex flex-wrap gap-2">
        {c.status === "pending" && (
          <Button disabled={busy} onClick={() => void status("activate", "pending", null, "live")}>
            Activate…
          </Button>
        )}
        {c.status === "suspended" && (
          <Button disabled={busy} onClick={() => void status("reactivate", "suspended", null, "live again")}>
            Reactivate…
          </Button>
        )}
      </div>
      {c.status === "active" && (
        <TextAction
          label="Reason for suspending (required)"
          action="Suspend…"
          busy={busy}
          onSend={(reason) => status("suspend", "active", reason.replace(/\s+/g, " "), "suspended")}
        />
      )}
      {c.claimed ? (
        <TransferOwner
          busy={busy}
          onSend={(body) =>
            act(
              { action: "creator.owner.transfer" },
              body,
              (g) => creators.transferOwner(c.id, body, g),
              (d) =>
                d.changed
                  ? `Moved to the new owner. ${d.sessions_revoked} session(s) of the old owner were ended. Its OBS links stopped working: the new owner makes new ones.${blockText(d.donation_block)}`
                  : "That account already owns this creator: nothing changed.",
              { who, ownerId: body.user_id },
            )
          }
        />
      ) : (
        <TextAction
          label="Owner's account id"
          action="Make owner…"
          busy={busy}
          onSend={(user_id) =>
            act(
              { action: "creator.owner.assign" },
              { user_id },
              (g) => creators.assignOwner(c.id, user_id, g),
              (d) => `The owner is set.${blockText(d.donation_block)}`,
              { who, ownerId: user_id },
            )
          }
        />
      )}
      <TextAction
        label="New display name (at most 3 changes in 30 days)"
        action="Rename…"
        max={100}
        busy={busy}
        onSend={(text) => {
          const params = { name: oneLine(text) };
          return act(
            { action: "creator.rename", params },
            params,
            (g) => creators.rename(c.slug, params.name, g),
            (d) =>
              d.result === "applied" ? `Renamed to ${d.name}.` : "It already has that name: nothing changed.",
            { who, always: true },
          );
        }}
      />
      <FeeRate
        busy={busy}
        onSend={(body) =>
          act(
            { action: "creator.fee_rate.set" },
            body,
            async (g) => {
              const r = await creators.setFeeRate(c.id, body, g);
              // These two refuse before any change, so they are refusals, not an unsure outcome.
              if (
                !r.ok &&
                r.error.kind === "http" &&
                (r.error.code === "fee_protections_unverified" || r.error.code === "unknown_answer")
              )
                return { ...r, error: { ...r.error, status: 409 } };
              return r;
            },
            (d) =>
              `${c.name}'s platform fee is set to ${percentOf(d.fee_bp)}% from ${d.effective_from ? when(d.effective_from) : "now"}.`,
            { who, always: true },
          )
        }
      />
      <div className="space-y-1">
        <p className="text-sm font-medium">Custom Soundboard</p>
        <div className="flex flex-wrap gap-2">
          {[true, false].map((enabled) => (
            <Button
              key={String(enabled)}
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() =>
                void act(
                  { action: "creator.soundboard" },
                  { enabled },
                  (g) => creators.soundboard(c.id, enabled, g),
                  (d) =>
                    d.changed
                      ? `Custom Soundboard ${d.soundboard_enabled ? "allowed" : "turned off"}.`
                      : `Custom Soundboard already ${d.soundboard_enabled ? "allowed" : "off"}: nothing changed.`,
                  { who },
                )
              }
            >
              {enabled ? "Allow…" : "Turn off…"}
            </Button>
          ))}
        </div>
      </div>
    </section>
  );
}

/**
 * The creator's platform fee. This screen does not show the fee in force yet (it waits for 0154), and says so
 * rather than showing a figure. Success is said only for the API's own answer.
 */
function FeeRate({ busy, onSend }: { busy: boolean; onSend: (body: FeeBody) => Promise<boolean> }) {
  const ids = { percent: useId(), from: useId(), reason: useId() };
  const [percent, setPercent] = useState("");
  const [from, setFrom] = useState("");
  const [reason, setReason] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  return (
    <form
      method="post"
      aria-label="Platform fee"
      className="space-y-2"
      onSubmit={(e) => {
        e.preventDefault();
        const built = feeBody({ percent, from, reason });
        setProblem(built.ok ? null : built.text);
        if (built.ok)
          void onSend(built.body).then((ok) => ok && (setPercent(""), setFrom(""), setReason("")));
      }}
    >
      <p className="text-sm font-medium">Platform fee</p>
      <p className="text-sm text-muted-foreground">
        The current fee is not shown here yet. A new fee applies only to donations created after it takes
        effect.
      </p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.percent}>New fee (%)</Label>
          <Input
            id={ids.percent}
            inputMode="decimal"
            value={percent}
            onChange={(e) => setPercent(e.target.value)}
          />
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.from}>From (empty: now)</Label>
          <Input id={ids.from} type="datetime-local" value={from} onChange={(e) => setFrom(e.target.value)} />
        </div>
        <div className="flex flex-col gap-1">
          <Label htmlFor={ids.reason}>Reason for the new fee (required)</Label>
          <Input id={ids.reason} value={reason} maxLength={500} onChange={(e) => setReason(e.target.value)} />
        </div>
        <Button type="submit" size="sm" variant="secondary" disabled={busy}>
          Set the fee…
        </Button>
      </div>
      {problem && (
        <p role="alert" className="text-sm text-destructive">
          {problem}
        </p>
      )}
    </form>
  );
}

function TextAction({
  label,
  action,
  max = 500,
  busy,
  onSend,
}: {
  label: string;
  action: string;
  max?: number;
  busy: boolean;
  onSend: (text: string) => Promise<boolean>;
}) {
  const id = useId();
  const [text, setText] = useState("");
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (!text.trim()) return;
    if (await onSend(text.trim())) setText("");
  }
  return (
    <form method="post" onSubmit={(e) => void submit(e)} className="flex flex-wrap items-end gap-2">
      <div className="flex flex-col gap-1">
        <Label htmlFor={id}>{label}</Label>
        <Input id={id} value={text} maxLength={max} onChange={(e) => setText(e.target.value)} />
      </div>
      <Button type="submit" size="sm" variant="secondary" disabled={busy || !text.trim()}>
        {action}
      </Button>
    </form>
  );
}

function TransferOwner({
  busy,
  onSend,
}: {
  busy: boolean;
  onSend: (body: { user_id: string; expected_owner_id: string }) => Promise<boolean>;
}) {
  const ids = { to: useId(), from: useId() };
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const f = new FormData(form);
    const body = {
      user_id: String(f.get("user_id") ?? "").trim(),
      expected_owner_id: String(f.get("expected_owner_id") ?? "").trim(),
    };
    if (!body.user_id || !body.expected_owner_id) return;
    if (await onSend(body)) form.reset();
  }
  return (
    <form
      method="post"
      onSubmit={(e) => void submit(e)}
      className="space-y-2 rounded-md border border-border p-3"
    >
      <p className="text-sm font-medium">Move to another owner</p>
      <p className="text-xs text-muted-foreground">
        The API checks the current owner first, so a stale or wrong id changes nothing.
      </p>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.from}>Current owner&apos;s account id</Label>
        <Input id={ids.from} name="expected_owner_id" maxLength={64} required />
      </div>
      <div className="flex flex-col gap-1">
        <Label htmlFor={ids.to}>New owner&apos;s account id</Label>
        <Input id={ids.to} name="user_id" maxLength={64} required />
      </div>
      <Button type="submit" size="sm" variant="secondary" disabled={busy}>
        Move owner…
      </Button>
    </form>
  );
}

function NewCreator({
  active,
  busy,
  onSend,
}: {
  active: boolean;
  busy: boolean;
  onSend: (body: {
    slug: string;
    name: string;
    brand_color?: string;
    order_prefix?: string;
  }) => Promise<boolean>;
}) {
  const ids = { slug: useId(), name: useId(), colour: useId(), prefix: useId() };
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const f = new FormData(form);
    const text = (k: string) => String(f.get(k) ?? "").trim();
    if (!text("slug") || !text("name")) return;
    const sent = await onSend({
      slug: text("slug"),
      name: text("name"),
      ...(text("brand_color") ? { brand_color: text("brand_color") } : {}),
      ...(text("order_prefix") ? { order_prefix: text("order_prefix") } : {}),
    });
    if (sent) form.reset();
  }
  return (
    <details className="rounded-md border border-border p-3">
      <summary className="cursor-pointer text-sm font-medium">New creator</summary>
      <form method="post" onSubmit={(e) => void submit(e)} className="mt-3 space-y-2">
        {[
          [ids.slug, "slug", "Page address (slug)", true],
          [ids.name, "name", "Creator name", true],
          [ids.colour, "brand_color", "Accent colour, #RRGGBB (optional)", false],
          [ids.prefix, "order_prefix", "Order prefix (optional)", false],
        ].map(([id, name, label, required]) => (
          <div key={String(name)} className="flex flex-col gap-1">
            <Label htmlFor={String(id)}>{String(label)}</Label>
            <Input id={String(id)} name={String(name)} required={Boolean(required)} />
          </div>
        ))}
        <p className="text-xs text-muted-foreground">
          It starts pending, with no owner, paid into the &quot;primary&quot; payment account.{" "}
          {active ? "Your passkey approves the exact values first." : "You confirm the exact values first."}
        </p>
        <Button type="submit" size="sm" disabled={busy}>
          Create…
        </Button>
      </form>
    </details>
  );
}
