"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useRef, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { imageSrc, type Creator, type Pricing } from "./creator";
import { donorApi } from "./donor-api";
import { mediaLimitBytes } from "./uploads";

/** What a donor sends with the payment. */
export type Kind = "text" | "voice" | "media" | "hypersound" | "ai_sfx" | "ai_music";

export const KIND_LABELS: Record<Kind, string> = {
  text: "Message",
  voice: "Voice message",
  media: "Picture",
  hypersound: "HyperSound",
  ai_sfx: "AI sound effect",
  ai_music: "AI music",
};

/** The kinds this creator takes: the API refuses the others (403), so they are never offered. */
export function kindsFor(creator: Creator): Kind[] {
  return [
    "text",
    "voice", // no creator switch: the creator's voice tiers set its length
    ...(creator.media_upload_enabled && mediaLimitBytes(creator) > 0 ? (["media"] as const) : []),
    ...(creator.hypersound_enabled ? (["hypersound"] as const) : []),
    ...(creator.ai_sfx_enabled ? (["ai_sfx"] as const) : []),
    ...(creator.ai_music_enabled ? (["ai_music"] as const) : []),
  ];
}

export function minimumFor(prices: Pricing, kind: Kind): number {
  return {
    text: prices.min_text,
    voice: prices.min_voice,
    media: prices.min_media,
    hypersound: prices.min_hypersound,
    ai_sfx: prices.min_ai_sfx,
    ai_music: prices.min_ai_music,
  }[kind];
}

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

/** The HyperSound list: loaded when the donor picks HyperSound, previews on request only (they are rate limited). */
export function SoundPicker({
  creator,
  value,
  onChange,
}: {
  creator: Creator;
  value: string;
  onChange: (url: string) => void;
}) {
  const [sounds, setSounds] = useState<Sound[] | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  const [playing, setPlaying] = useState<string | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  // Every click, Stop and unmount moves this on: an answer or audio event from an older preview then does nothing.
  const turn = useRef(0);

  useEffect(() => {
    let live = true;
    const previews = turn;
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
      previews.current++; // the counter itself, not a value read at mount: older previews must stop
      audio.current?.pause();
    };
  }, [creator.slug, creator.soundboard_enabled]);

  async function preview(sound: Sound) {
    const mine = ++turn.current;
    const current = () => turn.current === mine;
    audio.current?.pause();
    if (playing === sound.audio_url) return setPlaying(null); // Stop
    setProblem(null);
    setPlaying(sound.audio_url); // Stop is offered while the signed URL is asked for
    const result = await donorApi.preview(creator.slug, sound.audio_url);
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
  return (
    <fieldset className="space-y-2">
      <legend className="text-sm font-medium">Choose a sound</legend>
      <ul className="max-h-64 space-y-1 overflow-y-auto rounded-md border border-border p-2">
        {sounds.map((sound) => (
          <li key={sound.audio_url} className="flex items-center justify-between gap-3">
            <label className="flex min-w-0 items-center gap-2 text-sm">
              <input
                type="radio"
                name="hypersound"
                value={sound.audio_url}
                required
                checked={value === sound.audio_url}
                onChange={() => onChange(sound.audio_url)}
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
              aria-label={`${playing === sound.audio_url ? "Stop" : "Play"} ${sound.display_name}`}
              onClick={() => void preview(sound)}
            >
              {playing === sound.audio_url ? "Stop" : "Play"}
            </Button>
          </li>
        ))}
      </ul>
      {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
    </fieldset>
  );
}
