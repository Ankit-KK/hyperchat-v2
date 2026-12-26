"use client";

import {
  Alert,
  ArrowDown,
  ArrowUp,
  Button,
  Eye,
  EyeOff,
  IconButton,
  Input,
  Pencil,
  Play,
  SlidersHorizontal,
} from "@hyperchat/ui";
import type { ApiResult } from "@hyperchat/api-client";
import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { FILE_INPUT, failure, type Outcome } from "../../../components/forms";
import {
  creatorApi,
  type Board,
  type BoardChanges,
  type CreatorRef,
  type Slot,
  type SoundboardTerms,
  type SoundFiles,
  type SoundKind,
} from "./creator-api";
import { SoundboardTermsPanel } from "./soundboard-terms";
import { when } from "./interactions";

const ORDER_MAX = 45; // backend/app/soundboard/rules.py ORDER_MAX and VISIBLE_MAX
const NAME_MAX = 60; // rules.NAME_MAX
/** The API's file rules (backend/app/soundboard/rules.py): checked here first, and again there on the bytes. */
const FILE_RULES: Record<SoundKind, { types: string[]; maxBytes: number; label: string; hint: string }> = {
  audio: {
    types: ["audio/mpeg", "audio/mp3"],
    maxBytes: 1_500_000,
    label: "Sound",
    hint: "MP3, at most 7 seconds and 1.5 MB.",
  },
  image: {
    types: ["image/gif", "image/png", "image/jpeg", "image/webp"],
    maxBytes: 3_000_000,
    label: "Picture",
    hint: "GIF, PNG, JPEG or WebP, up to 3 MB.",
  },
};

export function soundFileProblem(kind: SoundKind, file: File | null): string | null {
  const rule = FILE_RULES[kind];
  if (!file) return `Choose a ${rule.label.toLowerCase()}.`;
  if (!rule.types.includes(file.type) || file.size === 0 || file.size > rule.maxBytes)
    return `${rule.label}: ${rule.hint}`;
  return null;
}

const GATE_CODES = new Set(["soundboard_disabled", "soundboard_terms_required"]); // service._enabled

/** Why the board cannot be used, as plain text. The terms and the owner's acceptance are below it. */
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
 * section says so, with the terms and, for the owner, their acceptance (soundboard-terms.tsx).
 * Custom sounds (3d-2c): a new sound, a swap into a swappable place, a new sound file or picture, and deletion. Files
 * go straight to storage with the API's one-use PUT URL and are then confirmed by the API, which checks the bytes.
 * Replacing, swapping and deleting say what they do before the button that does it. The swap budget and cooldowns
 * are the API's, shown as answered.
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
  const tools: Tools = {
    replace: (slot, kind, file) => write(() => creatorApi.replaceSoundFile(creator.id, slot.id, kind, file)),
    swap: (slot, files) => write(() => creatorApi.swapSound(creator.id, slot.swappable_index!, files)),
    remove: (slot) => write(() => creatorApi.deleteSound(creator.id, slot.id)),
    swapBlock: () => null,
  };

  if (closed) {
    return (
      <section aria-labelledby="board-heading" className="space-y-3">
        <h2 id="board-heading" className="text-lg font-semibold">
          Custom Soundboard
        </h2>
        <p>{gateText(terms)}</p>
        {terms && !terms.revoked && (
          <SoundboardTermsPanel creator={creator} terms={terms} onRead={() => setAsked((n) => n + 1)} />
        )}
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

  const { budget } = board;
  const spent = budget.swaps_used >= budget.swaps_limit;
  tools.swapBlock = (slot) => {
    if (spent) return "No swaps left for now.";
    const until = budget.slot_cooldowns[String(slot.swappable_index)];
    return until ? `This place can be swapped again ${when(until)}.` : null;
  };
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
        <p className="text-sm">
          Swaps: {budget.swaps_used} of {budget.swaps_limit} used in the last {budget.window_days} days.
          {budget.next_budget_slot_frees_at &&
            ` One more frees up ${when(budget.next_budget_slot_frees_at)}.`}
        </p>
        {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
        {board.active.length === 0 ? (
          <p className="text-muted-foreground">No sounds are shown.</p>
        ) : (
          <ol className="divide-y divide-border/70 rounded-[10px] border border-border/70">
            {board.active.map((slot, i) => (
              <SoundRow
                key={`${slot.id}:${slot.order_index}:${slot.display_name}`}
                number={i + 1}
                creator={creator}
                slot={slot}
                busy={busy}
                onRename={rename}
                tools={tools}
              >
                {!slot.is_locked && (
                  <>
                    <IconButton
                      label={`Move ${slot.display_name} up`}
                      disabled={busy || !movable(i, -1)}
                      onClick={() => move(i, -1)}
                    >
                      <ArrowUp size={16} />
                    </IconButton>
                    <IconButton
                      label={`Move ${slot.display_name} down`}
                      disabled={busy || !movable(i, 1)}
                      onClick={() => move(i, 1)}
                    >
                      <ArrowDown size={16} />
                    </IconButton>
                    <IconButton
                      label={`Hide ${slot.display_name}`}
                      disabled={busy}
                      onClick={() => void change({ hide: [{ id: slot.id }] })}
                    >
                      <EyeOff size={16} />
                    </IconButton>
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
          <ul className="divide-y divide-border/70 rounded-[10px] border border-border/70">
            {board.hidden.map((slot) => (
              <SoundRow
                key={`${slot.id}:${slot.display_name}`}
                creator={creator}
                slot={slot}
                busy={busy}
                onRename={rename}
                tools={tools}
              >
                {!slot.is_locked && (
                  <IconButton
                    label={`Show ${slot.display_name}`}
                    disabled={busy || freeOrder === undefined}
                    onClick={() => void change({ unhide: [{ id: slot.id, order_index: freeOrder! }] })}
                  >
                    <Eye size={16} />
                  </IconButton>
                )}
              </SoundRow>
            ))}
          </ul>
        )}
        {freeOrder === undefined && (
          <p className="text-sm text-muted-foreground">Hide a sound first: the board is full.</p>
        )}
      </section>
      <section aria-labelledby="add-heading" className="space-y-3">
        <h2 id="add-heading" className="text-lg font-semibold">
          Add a sound
        </h2>
        <p className="text-sm text-muted-foreground">
          It starts under Hidden sounds: show it on the board when you want.
        </p>
        <SoundForm
          busy={busy}
          action="Add sound"
          onSend={(files) => write(() => creatorApi.addSound(creator.id, files))}
        />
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
  number,
  creator,
  slot,
  busy,
  onRename,
  tools,
  children,
}: {
  /** Its place on the board (decorative: the list numbers it); none for a hidden sound. */
  number?: number;
  creator: CreatorRef;
  slot: Slot;
  busy: boolean;
  onRename: (slot: Slot, name: string) => Promise<boolean>;
  tools: Tools;
  children?: ReactNode;
}) {
  const [renaming, setRenaming] = useState(false);
  const [changing, setChanging] = useState(false);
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
    // The website's compact numbered row (SoundboardPreview at 57a072f119, row C3), visual design only: the same
    // actions as icon buttons, each named for its sound; renaming and the change panel open below the row.
    <li className="space-y-2 px-3 py-2.5 text-sm sm:px-4">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        {number !== undefined && (
          <span aria-hidden="true" className="w-6 font-display text-lg tabular-nums text-muted-foreground">
            {String(number).padStart(2, "0")}
          </span>
        )}
        {slot.image_url ? (
          // eslint-disable-next-line @next/next/no-img-element -- a signed, short-lived URL: next/image would cache it
          <img src={slot.image_url} alt="" className="size-10 rounded-md border border-border object-cover" />
        ) : (
          <span className="size-10 rounded-md border border-border" aria-hidden />
        )}
        <span className="min-w-0 flex-1">
          <span className="block truncate font-medium">{slot.display_name}</span>
          <span className="block text-xs text-muted-foreground">
            {slot.audio_duration_s.toFixed(1)} s ·{" "}
            {slot.source === "custom" ? "Your sound" : "HyperChat sound"}
            {slot.is_locked ? " · Locked" : ""}
          </span>
        </span>
        {!renaming && (
          <span className="flex flex-wrap items-center gap-1 max-sm:basis-full">
            <IconButton label={`Play ${slot.display_name}`} onClick={() => void play()}>
              <Play size={16} />
            </IconButton>
            {!slot.is_locked && (
              <IconButton
                label={`Rename ${slot.display_name}`}
                disabled={busy}
                onClick={() => setRenaming(true)}
              >
                <Pencil size={16} />
              </IconButton>
            )}
            {children}
            {!slot.is_locked && (
              <IconButton
                label={`Change ${slot.display_name}`}
                disabled={busy}
                onClick={() => setChanging((c) => !c)}
                aria-expanded={changing}
                className={changing ? "bg-muted" : undefined}
              >
                <SlidersHorizontal size={16} />
              </IconButton>
            )}
          </span>
        )}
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
      ) : null}
      {changing && <ChangePanel slot={slot} busy={busy} tools={tools} />}
      {problem && <Alert tone="error">{problem}</Alert>}
    </li>
  );
}

type Tools = {
  replace: (slot: Slot, kind: SoundKind, file: File) => Promise<boolean>;
  swap: (slot: Slot, files: SoundFiles) => Promise<boolean>;
  remove: (slot: Slot) => Promise<boolean>;
  /** Why this slot cannot be swapped now (the API's budget or cooldown), or null. */
  swapBlock: (slot: Slot) => string | null;
};

/** What can change on one unlocked sound. Each part says what it does above the button that does it. */
function ChangePanel({ slot, busy, tools }: { slot: Slot; busy: boolean; tools: Tools }) {
  const [deleting, setDeleting] = useState(false);
  const block = slot.swappable_index != null ? tools.swapBlock(slot) : null;
  return (
    <div className="space-y-4 rounded-md border border-border p-3">
      {(["audio", "image"] as const).map((kind) => (
        <ReplaceFile
          key={kind}
          kind={kind}
          slot={slot}
          busy={busy}
          onSend={(file) => tools.replace(slot, kind, file)}
        />
      ))}
      {slot.swappable_index != null && (
        <div className="space-y-2">
          <p className="font-medium">Swap in a new sound</p>
          <p className="text-muted-foreground">
            A new sound, name and picture take this place. It uses one swap, and this place then waits before
            it can be swapped again.{" "}
            {slot.source === "custom"
              ? `${slot.display_name} and its picture are removed for good.`
              : `${slot.display_name} is hidden, not deleted.`}
          </p>
          {block ? (
            <p>{block}</p>
          ) : (
            <SoundForm busy={busy} action="Swap in this sound" onSend={(files) => tools.swap(slot, files)} />
          )}
        </div>
      )}
      {slot.source === "custom" && (
        <div className="space-y-2">
          <p className="font-medium">Delete</p>
          {deleting ? (
            <>
              <p>{slot.display_name} and its files are removed for good. This cannot be undone.</p>
              <div className="flex gap-2">
                <Button
                  type="button"
                  size="sm"
                  variant="destructive"
                  disabled={busy}
                  onClick={() => void tools.remove(slot)}
                >
                  Delete this sound
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="secondary"
                  disabled={busy}
                  onClick={() => setDeleting(false)}
                >
                  Cancel
                </Button>
              </div>
            </>
          ) : (
            <Button
              type="button"
              size="sm"
              variant="secondary"
              disabled={busy}
              onClick={() => setDeleting(true)}
            >
              Delete…
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

function FileField({
  kind,
  onPick,
  busy,
}: {
  kind: SoundKind;
  onPick: (file: File | null) => void;
  busy: boolean;
}) {
  const id = useId();
  const rule = FILE_RULES[kind];
  return (
    <div className="space-y-1">
      <label htmlFor={id} className="block text-xs font-medium">
        {rule.label}
      </label>
      <input
        id={id}
        type="file"
        accept={rule.types.join(",")}
        disabled={busy}
        onChange={(e) => onPick(e.target.files?.[0] ?? null)}
        className={FILE_INPUT}
      />
      <p className="text-xs text-muted-foreground">{rule.hint}</p>
    </div>
  );
}

/** A new sound file or picture for one sound: the old one is replaced (and removed) when the API accepts it. */
function ReplaceFile({
  kind,
  slot,
  busy,
  onSend,
}: {
  kind: SoundKind;
  slot: Slot;
  busy: boolean;
  onSend: (file: File) => Promise<boolean>;
}) {
  const [file, setFile] = useState<File | null>(null);
  const [round, setRound] = useState(0); // a new file input after a send
  const bad = file ? soundFileProblem(kind, file) : null;
  const what = kind === "audio" ? "sound file" : "picture";
  return (
    <div className="space-y-2">
      <p className="font-medium">New {what}</p>
      <p className="text-muted-foreground">
        The {what} of {slot.display_name} is replaced, and the old one is removed.
      </p>
      <FileField key={round} kind={kind} busy={busy} onPick={setFile} />
      {bad && <p className="text-xs text-destructive">{bad}</p>}
      <Button
        type="button"
        size="sm"
        disabled={busy || !file || Boolean(bad)}
        onClick={() => void onSend(file!).then((ok) => ok && (setFile(null), setRound((n) => n + 1)))}
      >
        Replace the {what}
      </Button>
    </div>
  );
}

/** Name, sound and picture for a new sound or a swap; checked here before anything is uploaded. */
function SoundForm({
  busy,
  action,
  onSend,
}: {
  busy: boolean;
  action: string;
  onSend: (files: SoundFiles) => Promise<boolean>;
}) {
  const [name, setName] = useState("");
  const [audio, setAudio] = useState<File | null>(null);
  const [image, setImage] = useState<File | null>(null);
  const [round, setRound] = useState(0);
  const [tried, setTried] = useState(false);
  const nameId = useId();
  const trimmed = name.trim();
  const problems = [
    trimmed.length === 0
      ? "Enter a name."
      : trimmed.length > NAME_MAX
        ? `Name: at most ${NAME_MAX} characters.`
        : null,
    soundFileProblem("audio", audio),
    soundFileProblem("image", image),
  ].filter(Boolean);

  return (
    <form
      method="post"
      noValidate
      key={round}
      className="space-y-3"
      onSubmit={(e) => {
        e.preventDefault();
        setTried(true);
        if (problems.length || !audio || !image) return;
        void onSend({ display_name: trimmed, audio, image }).then((ok) => {
          if (!ok) return;
          setName("");
          setAudio(null);
          setImage(null);
          setTried(false);
          setRound((n) => n + 1);
        });
      }}
    >
      <div className="space-y-1">
        <label htmlFor={nameId} className="block text-xs font-medium">
          Name
        </label>
        <Input id={nameId} value={name} onChange={(e) => setName(e.target.value)} disabled={busy} />
      </div>
      <FileField kind="audio" busy={busy} onPick={setAudio} />
      <FileField kind="image" busy={busy} onPick={setImage} />
      {tried && problems.length > 0 && (
        <ul className="text-xs text-destructive">
          {problems.map((p) => (
            <li key={p}>{p}</li>
          ))}
        </ul>
      )}
      <Button type="submit" size="sm" disabled={busy}>
        {busy ? "Uploading…" : action}
      </Button>
    </form>
  );
}
