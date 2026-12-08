"use client";

import { Alert, IconButton, Play, Square } from "@hyperchat/ui";
import { useEffect, useRef, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { imageSrc, type Creator } from "./creator";
import { donorApi } from "./donor-api";

export { KIND_LABELS, kindsFor, minimumFor, type Kind } from "./kinds";

export type Sound = { audio_url: string; display_name: string; thumb_url: string | null };

/** `hypersounds/…`, the library object a URL names (the API compares the same key), or null for anything else. */
function libraryKey(url: string): string | null {
  try {
    const path = decodeURIComponent(new URL(url).pathname);
    const at = path.indexOf("/hypersounds/");
    return at < 0 ? null : path.slice(at + 1);
  } catch {
    return null;
  }
}

/**
 * The sounds a donor can buy, as the API decides them (backend/app/public/soundboard.py `sellable`): the library; with
 * the creator's board on, only the library sounds the board shows, in its order and names. A creator's own board audio
 * is never offered: only library objects are sold.
 */
export function buyableSounds(library: Sound[], board: Sound[] | null): Sound[] {
  if (!board) return library;
  const keys = new Set(library.map((s) => libraryKey(s.audio_url)).filter(Boolean));
  return board.filter((s) => keys.has(libraryKey(s.audio_url)));
}

export type SoundPreview = {
  /** The URL of the sound playing (or being fetched), or null. */
  playing: string | null;
  problem: Outcome;
  /** Play this sound's preview, or stop it when it is the one playing. */
  toggle: (url: string) => void;
  /** Stop any preview (and drop any answer still on its way): the sound kind was left. */
  stop: () => void;
};

/**
 * Sound previews, on request only (they are rate limited): one player per form, shared by the list and the chosen
 * sound's summary row, so a preview survives the phone sheet closing and two never play at once.
 */
export function useSoundPreview(slug: string): SoundPreview {
  const [problem, setProblem] = useState<Outcome>(null);
  const [playing, setPlaying] = useState<string | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  // Every click, Stop and unmount moves this on: an answer or audio event from an older preview then does nothing.
  const turn = useRef(0);
  useEffect(() => {
    const previews = turn;
    return () => {
      previews.current++; // the counter itself, not a value read at mount: older previews must stop
      audio.current?.pause();
    };
  }, []);

  async function toggle(url: string) {
    const mine = ++turn.current;
    const current = () => turn.current === mine;
    audio.current?.pause();
    if (playing === url) return setPlaying(null); // Stop
    setProblem(null);
    setPlaying(url); // Stop is offered while the signed URL is asked for
    const result = await donorApi.preview(slug, url);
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
  function stop() {
    turn.current++;
    audio.current?.pause();
    setPlaying(null);
  }
  return { playing, problem, toggle: (url) => void toggle(url), stop };
}

/** The HyperSound list, loaded when the donor picks HyperSound. */
export function SoundPicker({
  creator,
  value,
  onChange,
  preview,
  inSheet = false,
}: {
  creator: Creator;
  value: string;
  /** The chosen sound's URL and its name (for the review). */
  onChange: (url: string, name: string) => void;
  preview: SoundPreview;
  /** In a sheet whose title already says "Choose a sound": the legend is for screen readers only. */
  inSheet?: boolean;
}) {
  const [sounds, setSounds] = useState<Sound[] | null>(null);
  const [query, setQuery] = useState("");
  const [problem, setProblem] = useState<Outcome>(null);
  const { playing } = preview;

  useEffect(() => {
    let live = true;
    void Promise.all([
      donorApi.hypersounds(),
      creator.soundboard_enabled ? donorApi.soundboard(creator.slug) : Promise.resolve(null),
    ]).then(([library, board]) => {
      if (!live) return;
      if (!library.ok) return setProblem(failure(library));
      // Only a 404 means no usable board (the API then sells the whole library). Any other failure: the API still
      // sells only the board's sounds, so the list is not guessed.
      const noBoard = !board || (!board.ok && board.error.kind === "http" && board.error.status === 404);
      if (board && !board.ok && !noBoard) return setProblem(failure(board));
      setSounds(buyableSounds(library.data.sounds, board?.ok ? board.data.sounds : null));
    });
    return () => {
      live = false;
    };
  }, [creator.slug, creator.soundboard_enabled]);

  if (problem && !sounds) return <Alert tone={problem.tone}>{problem.text}</Alert>;
  if (!sounds) return <p className="text-sm text-muted-foreground">Loading sounds…</p>;
  if (!sounds.length) return <Alert tone="info">No HyperSounds are available right now.</Alert>;
  // Search filters the loaded list by name only (the website prototype's SoundPicker at 57a072f119); which sounds
  // may be sold is still the API's list, unchanged.
  const shown = sounds.filter((s) => s.display_name.toLowerCase().includes(query.trim().toLowerCase()));
  return (
    <fieldset className="space-y-2">
      <legend className={inSheet ? "sr-only" : "text-sm font-medium"}>Choose a sound</legend>
      <label className="block">
        <span className="sr-only">Search sounds</span>
        <input
          type="search"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          placeholder="Search sounds"
          className="h-10 w-full rounded-md border border-border bg-background px-3 text-sm"
        />
      </label>
      {shown.length === 0 && (
        <p className="text-sm text-muted-foreground">No sound matches “{query.trim()}”.</p>
      )}
      {/* Roomy screens: two columns of compact rows (about three high), so Amount and Send stay on the first screen;
          a mouse gets 32 px targets, touch keeps 44 px (pointer: coarse). */}
      <ul className="grid max-h-60 gap-1 overflow-y-auto rounded-[10px] border border-border p-1.5 roomy:max-h-[10.5rem] roomy:grid-cols-2 roomy:pointer-fine:max-h-[8.25rem]">
        {shown.map((sound) => (
          <li
            key={sound.audio_url}
            className={`flex min-w-0 items-center justify-between gap-2 rounded-[7px] px-2 py-0.5 ${value === sound.audio_url ? "bg-muted" : ""}`}
          >
            <label className="flex min-w-0 flex-1 cursor-pointer items-center gap-3 text-sm">
              <input
                type="radio"
                name="hypersound"
                value={sound.audio_url}
                checked={value === sound.audio_url}
                onChange={() => onChange(sound.audio_url, sound.display_name)}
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
            <IconButton
              label={`${playing === sound.audio_url ? "Stop" : "Play"} ${sound.display_name}`}
              onClick={() => preview.toggle(sound.audio_url)}
              className="pointer-fine:size-8"
            >
              {playing === sound.audio_url ? <Square size={16} /> : <Play size={16} />}
            </IconButton>
          </li>
        ))}
      </ul>
      {(problem ?? preview.problem) && (
        <Alert tone={(problem ?? preview.problem)!.tone}>{(problem ?? preview.problem)!.text}</Alert>
      )}
    </fieldset>
  );
}
