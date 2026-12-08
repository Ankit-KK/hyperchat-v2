"use client";

import { Alert, Button, Input } from "@hyperchat/ui";
import type { ApiResult } from "@hyperchat/api-client";
import { useEffect, useRef, useState, type ReactNode } from "react";
import { failure, type Outcome } from "../../../components/forms";
import {
  creatorApi,
  type Board,
  type BoardChanges,
  type CreatorRef,
  type Slot,
  type SoundboardTerms,
} from "./creator-api";

const ORDER_MAX = 45; // backend/app/soundboard/rules.py ORDER_MAX and VISIBLE_MAX
const NAME_MAX = 60; // rules.NAME_MAX
const GATE_CODES = new Set(["soundboard_disabled", "soundboard_terms_required"]); // service._enabled

/** Why the board cannot be used, as plain text. There is no accept control here (owner decision, 3d-2b). */
function gateText(terms: SoundboardTerms | null): string {
  if (terms?.revoked) return "The Custom Soundboard has been switched off for this creator by HyperChat.";
  return "The Custom Soundboard is not available yet.";
}

const codeOf = (r: ApiResult<unknown>) => (!r.ok && r.error.kind === "http" ? r.error.code : null);

/**
 * The creator's Custom Soundboard: the API's board (visible sounds in order, hidden ones), a preview of each sound,
 * and hide, show, rename, move and restore. Every change is one request, then the board is read again. Pictures and
 * sounds are private objects: the board answers signed picture URLs, and a sound is played through POST /play on
 * each click; neither is stored. When the API closes the gate (not enabled, terms not accepted or revoked), the whole
 * section says so, with nothing to accept.
 * Custom sound uploads, swaps, replacements and deletion come in 3d-2c.
 */
export function SoundboardView({ creator }: { creator: CreatorRef }) {
  const [terms, setTerms] = useState<SoundboardTerms | null>(null);
  const [board, setBoard] = useState<Board | null>(null);
  const [closed, setClosed] = useState<string | null>(null); // a gate code from any soundboard call
  const [problem, setProblem] = useState<Outcome>(null);
  const [asked, setAsked] = useState(0);
  const [busy, setBusy] = useState(false);
  const [confirmRestore, setConfirmRestore] = useState(false);
  const running = useRef(false);

  useEffect(() => {
    let live = true;
    void (async () => {
      const t = await creatorApi.soundboardTerms(creator.id);
      if (!live) return;
      if (!t.ok) return setProblem(failure(t));
      setTerms(t.data);
      if (!t.data.usable) return setClosed("terms");
      const b = await creatorApi.board(creator.id);
      if (!live) return;
      if (!b.ok) {
        const code = codeOf(b);
        return code && GATE_CODES.has(code) ? setClosed(code) : setProblem(failure(b));
      }
      setClosed(null);
      setBoard(b.data);
    })();
    return () => {
      live = false;
    };
  }, [creator.id, asked]);

  /** One write at a time; a closed gate switches the section, anything else is shown; then the board is read. */
  async function write(send: () => Promise<ApiResult<unknown>>): Promise<boolean> {
    if (running.current) return false;
    running.current = true;
    setBusy(true);
    setProblem(null);
    const r = await send();
    running.current = false;
    setBusy(false);
    const code = codeOf(r);
    if (code && GATE_CODES.has(code)) {
      setBoard(null);
      setClosed(code);
      return false;
    }
    if (!r.ok) setProblem(failure(r));
    setAsked((n) => n + 1);
    return r.ok;
  }
  const change = (changes: BoardChanges) => write(() => creatorApi.changeBoard(creator.id, changes));
  const rename = (slot: Slot, name: string) => change({ update: [{ id: slot.id, display_name: name }] });

  if (closed) {
    return (
      <section aria-labelledby="board-heading" className="space-y-3">
        <h2 id="board-heading" className="text-lg font-semibold">
          Custom Soundboard
        </h2>
        <p>{gateText(terms)}</p>
        <p className="text-sm text-muted-foreground">
          HyperSounds that viewers send with a message are not affected.
        </p>
      </section>
    );
  }
  if (!board) {
    return problem ? (
      <Alert tone={problem.tone}>{problem.text}</Alert>
    ) : (
      <p className="text-muted-foreground">Loading…</p>
    );
  }

  const used = new Set(board.active.map((s) => s.order_index));
  const freeOrder = Array.from({ length: ORDER_MAX + 1 }, (_, i) => i).find((i) => !used.has(i));

  /** Exchange places with the nearest movable sound that way; locked sounds keep their place. */
  function move(index: number, step: -1 | 1) {
    const a = board!.active[index]!;
    let j = index + step;
    while (board!.active[j]?.is_locked) j += step;
    const b = board!.active[j];
    if (!b || a.order_index == null || b.order_index == null) return;
    void change({
      reorder: [
        { id: a.id, order_index: b.order_index },
        { id: b.id, order_index: a.order_index },
      ],
    });
  }
  const movable = (index: number, step: -1 | 1) => {
    let j = index + step;
    while (board.active[j]?.is_locked) j += step;
    return Boolean(board.active[j]);
  };

  return (
    <div className="space-y-8">
      <section aria-labelledby="board-heading" className="space-y-3">
        <h2 id="board-heading" className="text-lg font-semibold">
          Custom Soundboard
        </h2>
        <p className="text-sm text-muted-foreground">
          The sounds viewers can pick, in this order. Locked sounds stay as they are. At most {ORDER_MAX} are
          shown.
        </p>
        {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
        {board.active.length === 0 ? (
          <p className="text-muted-foreground">No sounds are shown.</p>
        ) : (
          <ol className="divide-y divide-border rounded-md border border-border">
            {board.active.map((slot, i) => (
              <SoundRow
                key={`${slot.id}:${slot.order_index}:${slot.display_name}`}
                creator={creator}
                slot={slot}
                busy={busy}
                onRename={rename}
              >
                {!slot.is_locked && (
                  <>
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      disabled={busy || !movable(i, -1)}
                      onClick={() => move(i, -1)}
                      aria-label={`Move ${slot.display_name} up`}
                    >
                      Up
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      disabled={busy || !movable(i, 1)}
                      onClick={() => move(i, 1)}
                      aria-label={`Move ${slot.display_name} down`}
                    >
                      Down
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="secondary"
                      disabled={busy}
                      onClick={() => void change({ hide: [{ id: slot.id }] })}
                    >
                      Hide
                    </Button>
                  </>
                )}
              </SoundRow>
            ))}
          </ol>
        )}
      </section>
      <section aria-labelledby="hidden-heading" className="space-y-3">
        <h2 id="hidden-heading" className="text-lg font-semibold">
          Hidden sounds
        </h2>
        {board.hidden.length === 0 ? (
          <p className="text-muted-foreground">No hidden sounds.</p>
        ) : (
          <ul className="divide-y divide-border rounded-md border border-border">
            {board.hidden.map((slot) => (
              <SoundRow
                key={`${slot.id}:${slot.display_name}`}
                creator={creator}
                slot={slot}
                busy={busy}
                onRename={rename}
              >
                {!slot.is_locked && (
                  <Button
                    type="button"
                    size="sm"
                    variant="secondary"
                    disabled={busy || freeOrder === undefined}
                    onClick={() => void change({ unhide: [{ id: slot.id, order_index: freeOrder! }] })}
                  >
                    Show
                  </Button>
                )}
              </SoundRow>
            ))}
          </ul>
        )}
        {freeOrder === undefined && (
          <p className="text-sm text-muted-foreground">Hide a sound first: the board is full.</p>
        )}
      </section>
      <section aria-labelledby="restore-heading" className="space-y-3">
        <h2 id="restore-heading" className="text-lg font-semibold">
          Restore the default board
        </h2>
        {confirmRestore ? (
          <div className="space-y-2 rounded-md border border-border p-3 text-sm">
            <p>
              Your own sounds are hidden (kept, not deleted). Sounds you swapped in are removed, and
              HyperChat&apos;s sounds go back to their default names, sounds, pictures and places.
            </p>
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant="destructive"
                disabled={busy}
                onClick={() =>
                  void write(() => creatorApi.restoreBoard(creator.id)).then(() => setConfirmRestore(false))
                }
              >
                Restore the default board
              </Button>
              <Button
                type="button"
                size="sm"
                variant="secondary"
                disabled={busy}
                onClick={() => setConfirmRestore(false)}
              >
                Cancel
              </Button>
            </div>
          </div>
        ) : (
          <Button type="button" variant="secondary" disabled={busy} onClick={() => setConfirmRestore(true)}>
            Restore defaults…
          </Button>
        )}
      </section>
    </div>
  );
}

/** One sound: its picture, name, length and source; play on click; rename unless locked; the caller's buttons. */
function SoundRow({
  creator,
  slot,
  busy,
  onRename,
  children,
}: {
  creator: CreatorRef;
  slot: Slot;
  busy: boolean;
  onRename: (slot: Slot, name: string) => Promise<boolean>;
  children?: ReactNode;
}) {
  const [renaming, setRenaming] = useState(false);
  const [name, setName] = useState(slot.display_name);
  const [problem, setProblem] = useState<string | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  useEffect(() => () => audio.current?.pause(), []);

  async function play() {
    setProblem(null);
    const r = await creatorApi.playSound(creator.id, slot.audio_url);
    if (!r.ok) return setProblem(failure(r)?.text as string);
    audio.current?.pause();
    const player = (audio.current ??= new Audio());
    player.src = r.data.url;
    void player.play().catch(() => setProblem("This sound could not be played."));
  }

  const trimmed = name.trim();
  const nameProblem =
    trimmed.length === 0
      ? "Enter a name."
      : trimmed.length > NAME_MAX
        ? `At most ${NAME_MAX} characters.`
        : null;

  return (
    <li className="space-y-2 px-4 py-3 text-sm">
      <div className="flex flex-wrap items-center gap-3">
        {slot.image_url ? (
          // eslint-disable-next-line @next/next/no-img-element -- a signed, short-lived URL: next/image would cache it
          <img src={slot.image_url} alt="" className="size-10 rounded-md border border-border object-cover" />
        ) : (
          <span className="size-10 rounded-md border border-border" aria-hidden />
        )}
        <span className="font-medium">{slot.display_name}</span>
        <span className="text-xs text-muted-foreground">
          {slot.audio_duration_s.toFixed(1)} s · {slot.source === "custom" ? "Your sound" : "HyperChat sound"}
          {slot.is_locked ? " · Locked" : ""}
        </span>
      </div>
      {renaming ? (
        <form
          method="post"
          noValidate
          className="flex flex-wrap items-end gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (nameProblem) return;
            void onRename(slot, trimmed).then((ok) => ok && setRenaming(false));
          }}
        >
          <label className="space-y-1">
            <span className="block text-xs">New name for {slot.display_name}</span>
            <Input
              value={name}
              onChange={(e) => setName(e.target.value)}
              disabled={busy}
              aria-invalid={Boolean(nameProblem)}
            />
          </label>
          <Button type="submit" size="sm" disabled={busy || Boolean(nameProblem)}>
            Save name
          </Button>
          <Button
            type="button"
            size="sm"
            variant="secondary"
            disabled={busy}
            onClick={() => (setRenaming(false), setName(slot.display_name))}
          >
            Cancel
          </Button>
          {nameProblem && <p className="w-full text-xs text-destructive">{nameProblem}</p>}
        </form>
      ) : (
        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            size="sm"
            variant="secondary"
            onClick={() => void play()}
            aria-label={`Play ${slot.display_name}`}
          >
            Play
          </Button>
          {!slot.is_locked && (
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => setRenaming(true)}
              aria-label={`Rename ${slot.display_name}`}
            >
              Rename
            </Button>
          )}
          {children}
        </div>
      )}
      {problem && <Alert tone="error">{problem}</Alert>}
    </li>
  );
}
