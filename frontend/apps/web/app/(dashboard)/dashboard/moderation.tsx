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
import { plain } from "../../../lib/text";
import { filesOf, inr, kindOf, money, REVERSAL, STATUS, when } from "./interactions";
import { connectLive, type LiveState } from "./live-updates";
import { Moderators } from "./moderators";

export const POLL_MS = 60_000; // always, live or not: a socket can look open and be dead (a laptop that slept)
export const LIVE_GAP_MS = 3_000;

/** Runs `run` at once, then at most once every LIVE_GAP_MS; whatever happens meanwhile is one more run at the end. */
function grouped(run: () => void) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let again = false;
  const open = () => {
    timer = undefined;
    if (again) fire();
  };
  function fire() {
    if (timer !== undefined) {
      again = true;
      return;
    }
    again = false;
    timer = setTimeout(open, LIVE_GAP_MS);
    run();
  }
  return { fire, stop: () => clearTimeout(timer) };
}

/** The moderation queue (the API's queue is the authority), the banned donors and the moderators. */
export function Moderation({ creator }: { creator: CreatorRef }) {
  const [changed, setChanged] = useState(0); // bumped by a live event, the poll, Refresh or an action
  const [live, setLive] = useState<LiveState>("connecting");
  const bump = useCallback(() => setChanged((n) => n + 1), []);

  useEffect(() => {
    const events = grouped(bump); // a busy stream: each reload is two requests
    const disconnect = connectLive(creator.id, events.fire, setLive);
    return () => {
      disconnect();
      events.stop();
    };
  }, [creator.id, bump]);
  useEffect(() => {
    const timer = setInterval(bump, POLL_MS);
    return () => clearInterval(timer);
  }, [bump]);

  return (
    <div className="space-y-10">
      <div className="flex flex-wrap items-center gap-3 text-sm">
        <span role="status" className="text-muted-foreground">
          {live === "live"
            ? "Live: new interactions appear on their own, and the queue also refreshes every minute."
            : live === "connecting"
              ? "Connecting live updates… The queue refreshes every minute."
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

type Page = { status: QueueStatus; rows: QueueItem[]; pending: number; cursor: string | null; more: boolean };

function Queue({ creator, changed, onActed }: { creator: CreatorRef; changed: number; onActed: () => void }) {
  const filter = useId();
  const [status, setStatus] = useState<QueueStatus>("pending");
  const [page, setPage] = useState<Page | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  const generation = useRef(0); // each reload starts a new list: an older answer (a page or a reload) is ignored
  const loadingMore = useRef(false);
  const [moreBusy, setMoreBusy] = useState(false);

  useEffect(() => {
    const mine = ++generation.current;
    void creatorApi.queue(creator.id, status, null).then((r) => {
      if (mine !== generation.current) return;
      if (!r.ok) return setProblem(failure(r));
      setProblem(null);
      setPage({
        status,
        rows: r.data.donations,
        pending: r.data.pending_count,
        cursor: r.data.next_cursor,
        more: r.data.has_more,
      });
    });
  }, [creator.id, status, changed]);

  async function loadMore() {
    if (loadingMore.current || !page?.cursor || page.status !== status) return;
    loadingMore.current = true;
    setMoreBusy(true);
    setProblem(null);
    const mine = generation.current;
    const r = await creatorApi.queue(creator.id, status, page.cursor);
    loadingMore.current = false;
    setMoreBusy(false);
    if (mine !== generation.current) return; // a reload or a filter change came first: this page is not its list
    if (!r.ok) return setProblem(failure(r));
    setPage(
      (p) =>
        p && {
          ...p,
          rows: [...p.rows, ...r.data.donations],
          cursor: r.data.next_cursor,
          more: r.data.has_more,
        },
    );
  }

  // Only the rows of the chosen filter are ever shown: after a change the list waits for its own answer.
  const shown = page?.status === status ? page : null;
  return (
    <section aria-labelledby="queue-heading" className="space-y-3">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <h2 id="queue-heading" className="text-lg font-semibold">
          Moderation queue{page?.pending ? ` (${page.pending} waiting)` : ""}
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
      {!shown && !problem && <p className="text-muted-foreground">Loading…</p>}
      {shown && shown.rows.length === 0 && <p className="text-muted-foreground">Nothing here.</p>}
      {shown && shown.rows.length > 0 && (
        <ul className="space-y-3">
          {shown.rows.map((d) => (
            <QueueRow key={d.donation_id} creator={creator} item={d} onActed={onActed} />
          ))}
        </ul>
      )}
      {shown?.more && (
        <Button type="button" variant="secondary" disabled={moreBusy} onClick={() => void loadMore()}>
          Load more
        </Button>
      )}
    </section>
  );
}

/** The badge's border by status (the words carry the meaning; the colour only helps scanning). */
const STATUS_TONE: Record<string, string> = {
  pending: "border-primary/80 text-foreground",
  rejected: "border-destructive/70 text-foreground",
  approved: "border-border text-muted-foreground",
  auto_approved: "border-border text-muted-foreground",
};

function QueueRow({ creator, item, onActed }: { creator: CreatorRef; item: QueueItem; onActed: () => void }) {
  const reasonId = useId();
  const heldId = useId();
  const files = filesOf(item);
  const [unopened, setUnopened] = useState({ sound: false, picture: false }); // tried, and it did not open
  // A usability aid, not protection: the API accepts an approval whatever this page shows.
  const held = !files
    ? "This page cannot tell whether a voice message, sound or picture is attached, so it cannot be approved here. Reload the page."
    : unopened.sound || unopened.picture
      ? "It could not be opened, so it cannot be approved. Try again, or reject it."
      : null;
  const [busy, setBusy] = useState(false);
  const running = useRef(false); // one action at a time per row
  const [confirm, setConfirm] = useState<null | "ban_donor" | "reject">(null);
  const [reason, setReason] = useState("");
  const [outcome, setOutcome] = useState<Outcome>(null);
  const approved = item.moderation_status === "approved" || item.moderation_status === "auto_approved";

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
    setConfirm(null);
    onActed(); // the queue reloads from the API: the row moves or changes as the API now has it
  }

  // The API allows every correction (moderation.transition): approve a rejected one, reject an approved one.
  const actions: ModerationAction[] = [
    ...(approved ? [] : (["approve"] as const)),
    ...(item.moderation_status === "pending" ? (["reject"] as const) : []),
    ...(item.message ? [item.message_visible ? ("hide_message" as const) : ("unhide_message" as const)] : []),
  ];
  return (
    // The website's review row (ModerationPreview at 57a072f119, row C1), visual design only: a card with the status as
    // a badge in words; the actions, their confirmations and permissions are V2's, unchanged (no Undo).
    <li className="space-y-3 rounded-[10px] border border-border/70 p-4 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="font-medium">
            {plain(item.donor_name)}
            {item.is_donor_banned && <span className="ml-2 text-xs text-muted-foreground">(banned)</span>}
          </span>
          <span
            className={`rounded-full border px-2.5 py-0.5 text-xs ${STATUS_TONE[item.moderation_status] ?? ""}`}
          >
            {STATUS[item.moderation_status] ?? item.moderation_status}
          </span>
        </span>
        <span className="tabular-nums">
          {money(item.amount, item.currency)}
          {item.currency !== "INR" && (
            <span className="text-muted-foreground"> ({inr(item.amount_inr)})</span>
          )}
        </span>
      </div>
      <div className="flex flex-wrap gap-x-3 text-xs text-muted-foreground">
        <time dateTime={item.created_at}>{when(item.created_at)}</time>
        <span>{kindOf(item)}</span>
        {item.approved_by_label && <span>by {item.approved_by_label}</span>}
        {item.reversal_flag && (
          <span className="font-medium text-foreground">{REVERSAL[item.reversal_flag]}</span>
        )}
      </div>
      {item.message && (
        <p className="break-words">
          {plain(item.message)}
          {!item.message_visible && (
            <span className="ml-2 text-xs text-muted-foreground">(hidden on stream)</span>
          )}
        </p>
      )}
      {item.ai_prompt && <p className="break-words text-muted-foreground">Prompt: {plain(item.ai_prompt)}</p>}
      <MediaPreview
        creator={creator}
        item={item}
        onOpened={(what, ok) => setUnopened((u) => ({ ...u, [what]: !ok }))}
      />
      {files?.voice && <Transcript creator={creator} item={item} />}
      {approved && (files?.voice || files?.tts || files?.hypersound || item.ai_kind) && (
        <Replay creator={creator} item={item} />
      )}
      {held && actions.includes("approve") && (
        <p id={heldId} role="status" className="text-sm">
          {held}
        </p>
      )}
      <div className="flex flex-wrap gap-2 border-t border-border/60 pt-3">
        {actions.map((action) => (
          <Button
            key={action}
            type="button"
            size="sm"
            variant={action === "approve" ? "primary" : "secondary"}
            disabled={busy || (action === "approve" && held !== null)}
            aria-describedby={action === "approve" && held ? heldId : undefined}
            onClick={() => void act(action)}
          >
            {ACTION_LABEL[action]}
          </Button>
        ))}
        {approved && !confirm && (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            disabled={busy}
            onClick={() => setConfirm("reject")}
          >
            Reject…
          </Button>
        )}
        {!item.is_donor_banned && !confirm && (
          <Button
            type="button"
            size="sm"
            variant="secondary"
            disabled={busy}
            onClick={() => setConfirm("ban_donor")}
          >
            Ban donor…
          </Button>
        )}
      </div>
      {confirm === "reject" && (
        <div className="space-y-2 rounded-md border border-border p-3">
          {/* The 0031 writer debits what this interaction added to the donor total, nothing more. */}
          <p>
            Rejecting it also takes what it added off {plain(item.donor_name)}&apos;s total. You can approve
            it again later.
          </p>
          <div className="flex gap-2">
            <Button
              type="button"
              size="sm"
              variant="destructive"
              disabled={busy}
              onClick={() => void act("reject")}
            >
              Reject it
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
      {confirm === "ban_donor" && (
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
            {plain(item.donor_name)} will not be able to send interactions to you until you lift the ban. The
            ban also rejects this interaction
            {approved ? ", which takes what it added off their total" : ""}.
          </p>
          <div className="flex gap-2">
            <Button
              type="button"
              size="sm"
              variant="destructive"
              disabled={busy}
              onClick={() => void act("ban_donor")}
            >
              Ban {plain(item.donor_name)}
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
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
    </li>
  );
}

/**
 * Hear or see what was sent before deciding. The signed URLs (POST .../donations/{id}/media) are asked on the
 * creator's click only, used at once and never stored beyond the picture on screen or logged; a later click asks
 * again (they last two minutes). The dashboard host's CSP lets audio play only from the media bucket.
 */
function MediaPreview({
  creator,
  item,
  onOpened,
}: {
  creator: CreatorRef;
  item: QueueItem;
  onOpened: (what: "sound" | "picture", ok: boolean) => void;
}) {
  const [picture, setPicture] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const audio = useRef<HTMLAudioElement | null>(null);
  useEffect(() => () => audio.current?.pause(), []);

  const files = filesOf(item);
  const sound = files?.voice ? "voice" : files?.hypersound ? "hypersound" : null;
  if (!sound && !files?.picture) return null;

  function failed(what: "sound" | "picture", text: string) {
    setProblem(text);
    onOpened(what, false);
  }
  function opened(what: "sound" | "picture") {
    setProblem(null);
    onOpened(what, true);
  }

  async function fetchMedia(what: "sound" | "picture") {
    setBusy(true);
    setProblem(null);
    const r = await creatorApi.donationMedia(creator.id, item.donation_id);
    setBusy(false);
    if (!r.ok) {
      failed(what, failure(r)?.text as string);
      return null;
    }
    return r.data;
  }

  async function play() {
    const media = await fetchMedia("sound");
    const url = media && (sound === "voice" ? media.voice_url : media.hypersound_url);
    if (!media) return;
    if (!url) return failed("sound", "This sound cannot be played.");
    audio.current?.pause();
    const player = (audio.current ??= new Audio());
    player.src = url;
    void player.play().then(
      () => opened("sound"),
      () => failed("sound", "This sound could not be played."),
    );
  }

  async function show() {
    if (picture) return setPicture(null);
    const media = await fetchMedia("picture");
    if (!media) return;
    if (!media.media_url) return failed("picture", "This picture cannot be shown.");
    setPicture(media.media_url);
  }

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap gap-2">
        {sound && (
          <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => void play()}>
            {sound === "voice" ? "Play voice message" : "Play sound"}
          </Button>
        )}
        {files?.picture && (
          <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => void show()}>
            {picture ? "Hide picture" : "Show picture"}
          </Button>
        )}
      </div>
      {picture && (
        // eslint-disable-next-line @next/next/no-img-element -- a signed, two-minute URL: next/image would cache it
        <img
          src={picture}
          alt={`Sent by ${plain(item.donor_name)}`}
          onLoad={() => opened("picture")}
          onError={() => {
            setPicture(null);
            failed("picture", "This picture could not be shown.");
          }}
          className="max-h-64 rounded-md border border-border"
        />
      )}
      {problem && <p className="text-xs text-muted-foreground">{problem}</p>}
    </div>
  );
}

const REPLAY_WAIT_MS = 10_000; // the API refuses a second replay of a donation within 10 seconds

/** Plays an approved interaction's audio on stream again (the API queues it for OBS; it refuses anything else). */
function Replay({ creator, item }: { creator: CreatorRef; item: QueueItem }) {
  const [busy, setBusy] = useState(false);
  const [waiting, setWaiting] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  useEffect(() => {
    if (!waiting) return;
    const timer = setTimeout(() => setWaiting(false), REPLAY_WAIT_MS);
    return () => clearTimeout(timer);
  }, [waiting]);
  async function replay() {
    if (busy || waiting) return;
    setBusy(true);
    setNote(null);
    const r = await creatorApi.replay(creator.id, item.donation_id);
    setBusy(false);
    if (r.ok || (r.error.kind === "http" && r.error.code === "replayed_just_now")) setWaiting(true);
    setNote(
      r.ok
        ? "Added to the end of the queue. It plays after the alerts before it."
        : (failure(r)?.text as string),
    );
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Button
        type="button"
        size="sm"
        variant="secondary"
        disabled={busy || waiting}
        onClick={() => void replay()}
      >
        Replay on stream
      </Button>
      {note && <span className="text-xs text-muted-foreground">{note}</span>}
    </div>
  );
}

const TRANSCRIPT_STATE: Record<string, string> = {
  none: "Not transcribed yet.",
  pending: "Being transcribed…",
  queued: "Being transcribed…",
  running: "Being transcribed…",
  failed: "The transcription did not work.",
};

/** A voice message's transcript: read on request, asked for once (the worker makes it), then read again. */
function Transcript({ creator, item }: { creator: CreatorRef; item: QueueItem }) {
  const [state, setState] = useState<{ status: string; transcript: string | null } | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  async function run(ask: boolean) {
    if (busy) return;
    setBusy(true);
    setProblem(null);
    const r = ask
      ? await creatorApi.requestTranscription(creator.id, item.donation_id)
      : await creatorApi.transcription(creator.id, item.donation_id);
    setBusy(false);
    if (!r.ok) return setProblem(failure(r)?.text as string);
    setState(r.data);
  }

  return (
    <div className="space-y-1">
      <div className="flex flex-wrap items-center gap-2">
        {state === null ? (
          <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => void run(false)}>
            Transcript
          </Button>
        ) : state.status === "none" || state.status === "failed" ? (
          <Button type="button" size="sm" variant="secondary" disabled={busy} onClick={() => void run(true)}>
            Transcribe
          </Button>
        ) : (
          state.status !== "completed" && (
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => void run(false)}
            >
              Check again
            </Button>
          )
        )}
        {state && state.status !== "completed" && (
          <span className="text-xs text-muted-foreground">
            {TRANSCRIPT_STATE[state.status] ?? state.status}
          </span>
        )}
      </div>
      {state?.status === "completed" && (
        <p className="break-words rounded-md border border-border p-2 text-sm">
          {state.transcript || "(empty)"}
        </p>
      )}
      {problem && <p className="text-xs text-muted-foreground">{problem}</p>}
    </div>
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
            <BanRow
              key={`${ban.ban_id}:${ban.is_active}`}
              creator={creator}
              ban={ban}
              onLifted={() => setAsked((n) => n + 1)}
            />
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
        <span className="font-medium">{plain(ban.donor_name)}</span>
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
              Lift the ban on {plain(ban.donor_name)}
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
