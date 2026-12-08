"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import {
  creatorApi,
  type BannedDonor,
  type CreatorRef,
  type ModerationAction,
  type QueueItem,
  type QueueStatus,
} from "./creator-api";
import { inr, kindOf, money, REVERSAL, STATUS, when } from "./interactions";
import { connectLive, type LiveState } from "./live-updates";
import { Moderators } from "./moderators";

export const POLL_MS = 60_000; // when live updates are off: the queue still refreshes on its own, slowly

/** The moderation queue (the API's queue is the authority), the banned donors and the moderators. */
export function Moderation({ creator }: { creator: CreatorRef }) {
  const [changed, setChanged] = useState(0); // bumped by a live event, a poll, a refresh or an action
  const [live, setLive] = useState<LiveState>("connecting");
  const bump = useCallback(() => setChanged((n) => n + 1), []);

  useEffect(() => connectLive(creator.id, bump, setLive), [creator.id, bump]);
  useEffect(() => {
    if (live === "live") return;
    const timer = setInterval(bump, POLL_MS);
    return () => clearInterval(timer);
  }, [live, bump]);

  return (
    <div className="space-y-10">
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <span role="status" className="text-muted-foreground">
          {live === "live"
            ? "Live: new interactions appear on their own."
            : live === "connecting"
              ? "Connecting live updates…"
              : "Live updates are off: the queue refreshes every minute."}
        </span>
        <Button type="button" variant="secondary" size="sm" onClick={bump}>
          Refresh
        </Button>
      </div>
      <Queue creator={creator} changed={changed} onActed={bump} />
      <Bans creator={creator} changed={changed} />
      <Moderators creator={creator} />
    </div>
  );
}

const ACTION_LABEL: Record<ModerationAction, string> = {
  approve: "Approve",
  reject: "Reject",
  hide_message: "Hide message",
  unhide_message: "Show message",
  ban_donor: "Ban donor",
};

function Queue({ creator, changed, onActed }: { creator: CreatorRef; changed: number; onActed: () => void }) {
  const filter = useId();
  const [status, setStatus] = useState<QueueStatus>("pending");
  const [rows, setRows] = useState<QueueItem[]>([]);
  const [pendingCount, setPendingCount] = useState<number | null>(null);
  const [cursor, setCursor] = useState<string | null>(null);
  const [more, setMore] = useState(false);
  const [problem, setProblem] = useState<Outcome>(null);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    let live = true;
    void creatorApi.queue(creator.id, status, null).then((r) => {
      if (!live) return;
      setLoading(false);
      if (!r.ok) return setProblem(failure(r)); // the rows already shown stay until a reload succeeds
      setProblem(null);
      setRows(r.data.donations);
      setPendingCount(r.data.pending_count);
      setCursor(r.data.next_cursor);
      setMore(r.data.has_more);
    });
    return () => {
      live = false;
    };
  }, [creator.id, status, changed]);

  async function loadMore() {
    if (!cursor) return;
    setProblem(null);
    const r = await creatorApi.queue(creator.id, status, cursor);
    if (!r.ok) return setProblem(failure(r));
    setRows((seen) => [...seen, ...r.data.donations]);
    setCursor(r.data.next_cursor);
    setMore(r.data.has_more);
  }

  return (
    <section aria-labelledby="queue-heading" className="space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <h2 id="queue-heading" className="text-lg font-semibold">
          Moderation queue{pendingCount ? ` (${pendingCount} waiting)` : ""}
        </h2>
        <div className="flex flex-col gap-1">
          <label htmlFor={filter} className="text-sm font-medium">
            Show
          </label>
          <select
            id={filter}
            value={status}
            onChange={(e) => setStatus(e.target.value as QueueStatus)}
            className="h-10 rounded-md border border-border bg-background px-3"
          >
            <option value="pending">Waiting for review</option>
            <option value="approved">Approved</option>
            <option value="rejected">Rejected</option>
            <option value="all">All</option>
          </select>
        </div>
      </div>
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
      {!loading && rows.length === 0 && !problem && <p className="text-muted-foreground">Nothing here.</p>}
      {rows.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {rows.map((d) => (
            <QueueRow key={d.donation_id} creator={creator} item={d} onActed={onActed} />
          ))}
        </ul>
      )}
      {more && (
        <Button type="button" variant="secondary" onClick={() => void loadMore()}>
          Load more
        </Button>
      )}
    </section>
  );
}

function QueueRow({ creator, item, onActed }: { creator: CreatorRef; item: QueueItem; onActed: () => void }) {
  const reasonId = useId();
  const [busy, setBusy] = useState(false);
  const running = useRef(false); // one action at a time per row
  const [banning, setBanning] = useState(false);
  const [reason, setReason] = useState("");
  const [outcome, setOutcome] = useState<Outcome>(null);

  async function act(action: ModerationAction) {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setOutcome(null);
    const r = await creatorApi.moderate(
      creator.id,
      item.donation_id,
      action,
      action === "ban_donor" ? reason.trim() || undefined : undefined,
    );
    running.current = false;
    setBusy(false);
    if (!r.ok) return setOutcome(failure(r));
    setBanning(false);
    onActed(); // the queue reloads from the API: the row moves or changes as the API now has it
  }

  const actions: ModerationAction[] = [
    ...(item.moderation_status === "pending" ? (["approve", "reject"] as const) : []),
    ...(item.message ? [item.message_visible ? ("hide_message" as const) : ("unhide_message" as const)] : []),
  ];
  return (
    <li className="space-y-2 px-4 py-3 text-sm">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-medium">
          {item.donor_name}
          {item.is_donor_banned && <span className="ml-2 text-xs text-muted-foreground">(banned)</span>}
        </span>
        <span>
          {money(item.amount, item.currency)}
          {item.currency !== "INR" && (
            <span className="text-muted-foreground"> ({inr(item.amount_inr)})</span>
          )}
        </span>
      </div>
      <div className="flex flex-wrap gap-x-3 text-xs text-muted-foreground">
        <time dateTime={item.created_at}>{when(item.created_at)}</time>
        <span>{kindOf(item)}</span>
        <span>{STATUS[item.moderation_status] ?? item.moderation_status}</span>
        {item.approved_by_label && <span>by {item.approved_by_label}</span>}
        {item.reversal_flag && (
          <span className="font-medium text-foreground">{REVERSAL[item.reversal_flag]}</span>
        )}
      </div>
      {item.message && (
        <p className="break-words">
          {item.message}
          {!item.message_visible && (
            <span className="ml-2 text-xs text-muted-foreground">(hidden on stream)</span>
          )}
        </p>
      )}
      {item.ai_prompt && <p className="break-words text-muted-foreground">Prompt: {item.ai_prompt}</p>}
      <div className="flex flex-wrap gap-2">
        {actions.map((action) => (
          <Button
            key={action}
            type="button"
            size="sm"
            variant={action === "approve" ? "primary" : "secondary"}
            disabled={busy}
            onClick={() => void act(action)}
          >
            {ACTION_LABEL[action]}
          </Button>
        ))}
        {!item.is_donor_banned && !banning && (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            disabled={busy}
            onClick={() => setBanning(true)}
          >
            Ban donor…
          </Button>
        )}
      </div>
      {banning && (
        <div className="space-y-2 rounded-md border border-border p-3">
          <label htmlFor={reasonId} className="block text-sm font-medium">
            Reason (optional, kept with the ban)
          </label>
          <input
            id={reasonId}
            value={reason}
            maxLength={500}
            onChange={(e) => setReason(e.target.value)}
            className="h-10 w-full rounded-md border border-border bg-background px-3"
          />
          <p className="text-xs text-muted-foreground">
            {item.donor_name} will not be able to send interactions to you until you lift the ban.
          </p>
          <div className="flex gap-2">
            <Button
              type="button"
              size="sm"
              variant="destructive"
              disabled={busy}
              onClick={() => void act("ban_donor")}
            >
              Ban {item.donor_name}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => setBanning(false)}
            >
              Cancel
            </Button>
          </div>
        </div>
      )}
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
    </li>
  );
}

function Bans({ creator, changed }: { creator: CreatorRef; changed: number }) {
  const [bans, setBans] = useState<BannedDonor[] | null>(null);
  const [truncated, setTruncated] = useState(false);
  const [problem, setProblem] = useState<Outcome>(null);
  const [asked, setAsked] = useState(0);

  useEffect(() => {
    let live = true;
    void creatorApi.bans(creator.id).then((r) => {
      if (!live) return;
      if (!r.ok) return setProblem(failure(r));
      setProblem(null);
      setBans(r.data.banned_donors);
      setTruncated(r.data.truncated);
    });
    return () => {
      live = false;
    };
  }, [creator.id, changed, asked]);

  return (
    <section aria-labelledby="bans-heading" className="space-y-3">
      <h2 id="bans-heading" className="text-lg font-semibold">
        Banned donors
      </h2>
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
      {bans && bans.length === 0 && <p className="text-muted-foreground">No one is banned.</p>}
      {bans && bans.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border">
          {bans.map((ban) => (
            <BanRow key={ban.ban_id} creator={creator} ban={ban} onLifted={() => setAsked((n) => n + 1)} />
          ))}
        </ul>
      )}
      {truncated && <p className="text-xs text-muted-foreground">Only the most recent bans are listed.</p>}
    </section>
  );
}

function BanRow({ creator, ban, onLifted }: { creator: CreatorRef; ban: BannedDonor; onLifted: () => void }) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);

  async function unban() {
    if (busy) return;
    setBusy(true);
    const r = await creatorApi.unban(creator.id, ban.ban_id);
    setBusy(false);
    if (!r.ok) return setOutcome(failure(r));
    onLifted();
  }

  return (
    <li className="space-y-1 px-4 py-3 text-sm">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-medium">{ban.donor_name}</span>
        <span className="text-xs text-muted-foreground">
          {ban.is_active
            ? `Banned ${when(ban.created_at)}`
            : `Lifted ${ban.unbanned_at ? when(ban.unbanned_at) : ""}`}
        </span>
      </div>
      {ban.reason && <p className="text-muted-foreground">Reason: {ban.reason}</p>}
      {ban.is_active &&
        (confirming ? (
          <div className="flex gap-2">
            <Button type="button" size="sm" disabled={busy} onClick={() => void unban()}>
              Lift the ban on {ban.donor_name}
            </Button>
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => setConfirming(false)}
            >
              Cancel
            </Button>
          </div>
        ) : (
          <Button type="button" size="sm" variant="secondary" onClick={() => setConfirming(true)}>
            Lift ban…
          </Button>
        ))}
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
    </li>
  );
}
