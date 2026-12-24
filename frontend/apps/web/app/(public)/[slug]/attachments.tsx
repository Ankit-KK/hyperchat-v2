"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useRef, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { imageSrc, type Creator } from "./creator";
import { donorApi } from "./donor-api";

export { KIND_LABELS, kindsFor, minimumFor, type Kind } from "./kinds";

type Listed = { sound_id: string | null; display_name: string; thumb_url: string | null };
export type Sound = Listed & { sound_id: string };

/**
 * The sounds to offer: with the creator's board on, what the API marks `buyable`, in the board's order and names (a
 * creator's own sounds are not sold); else the library. Without a `sound_id` a sound cannot be named at checkout, so it
 * is not offered. The list can be about two minutes old: checkout decides again (donate-panel.tsx handles its refusal).
 */
export function buyableSounds(library: Listed[], board: (Listed & { buyable: boolean })[] | null): Sound[] {
  const listed = board ? board.filter((s) => s.buyable) : library;
  return listed.filter((s): s is Sound => !!s.sound_id);
}

/** The HyperSound list: loaded when the donor picks HyperSound, previews on request only (they are rate limited). */
export function SoundPicker({
  creator,
  value,
  onChange,
  fresh,
}: {
  creator: Creator;
  value: string;
  onChange: (soundId: string) => void;
  /** Skip the browser's cache (the API keeps its own a little longer): it refused a sound of the list shown before. */
  fresh: boolean;
}) {
  const [sounds, setSounds] = useState<Sound[] | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  // Rows, not identifiers: two rows of a board can be the same sound.
  const [playing, setPlaying] = useState<number | null>(null);
  const [picked, setPicked] = useState<number | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  // Every click, Stop and unmount moves this on: an answer or audio event from an older preview then does nothing.
  const turn = useRef(0);

  useEffect(() => {
    let live = true;
    const previews = turn;
    void (async () => {
      if (creator.soundboard_enabled) {
        const board = await donorApi.soundboard(creator.slug, fresh);
        if (!live) return;
        if (board.ok) return setSounds(buyableSounds([], board.data.sounds));
        // Only a 404 means no usable board (the API then sells the whole library). Any other failure: the API still
        // sells only the board's sounds, so the list is not guessed.
        if (!(board.error.kind === "http" && board.error.status === 404)) return setProblem(failure(board));
      }
      const library = await donorApi.hypersounds(fresh);
      if (!live) return;
      if (!library.ok) return setProblem(failure(library));
      setSounds(buyableSounds(library.data.sounds, null));
    })();
    return () => {
      live = false;
      previews.current++; // the counter itself, not a value read at mount: older previews must stop
      audio.current?.pause();
    };
  }, [creator.slug, creator.soundboard_enabled, fresh]);

  async function preview(sound: Sound, row: number) {
    const mine = ++turn.current;
    const current = () => turn.current === mine;
    audio.current?.pause();
    if (playing === row) return setPlaying(null); // Stop
    setProblem(null);
    setPlaying(row); // Stop is offered while the signed URL is asked for
    const result = await donorApi.preview(creator.slug, sound.sound_id);
    if (!current()) return;
    if (!result.ok) {
      setPlaying(null);
      return setProblem(failure(result));
    }
    const player = (audio.current ??= new Audio());
    player.src = result.data.url; // signed for a minute: never stored, asked again for the next preview
    const stopped = () => {
      if (!current()) return; // a newer preview or Stop interrupted this one: nothing failed
      setPlaying(null);
      setProblem({ tone: "error", text: "The preview could not be played. Please try again." });
    };
    player.onended = () => current() && setPlaying(null);
    player.onerror = stopped;
    void player.play().catch(stopped);
  }

  if (problem && !sounds) return <Alert tone={problem.tone}>{problem.text}</Alert>;
  if (!sounds) return <p className="text-sm text-muted-foreground">Loading sounds…</p>;
  if (!sounds.length) return <Alert tone="info">No HyperSounds are available right now.</Alert>;
  // A choice made before this list was loaded shows on its first row.
  const chosen = picked ?? sounds.findIndex((s) => s.sound_id === value);
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium">Choose a sound</legend>
      <ul className="max-h-64 space-y-1 overflow-y-auto rounded-md border border-border p-2">
        {sounds.map((sound, row) => (
          <li key={row} className="flex items-center justify-between gap-3">
            <label className="flex min-w-0 items-center gap-2 text-sm">
              <input
                type="radio"
                name="hypersound"
                value={sound.sound_id}
                required
                checked={chosen === row}
                onChange={() => {
                  setPicked(row);
                  onChange(sound.sound_id);
                }}
              />
              {imageSrc(sound.thumb_url) && (
                // eslint-disable-next-line @next/next/no-img-element -- signed, short-lived URL: next/image would cache it
                <img
                  src={imageSrc(sound.thumb_url)!}
                  alt=""
                  width={24}
                  height={24}
                  className="size-6 rounded object-cover"
                />
              )}
              <span className="truncate">{sound.display_name}</span>
            </label>
            <Button
              type="button"
              variant="secondary"
              size="sm"
              aria-label={`${playing === row ? "Stop" : "Play"} ${sound.display_name}`}
              onClick={() => void preview(sound, row)}
            >
              {playing === row ? "Stop" : "Play"}
            </Button>
          </li>
        ))}
      </ul>
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
    </fieldset>
  );
}
