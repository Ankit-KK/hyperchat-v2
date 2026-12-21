"use client";

import { Alert, Button } from "@hyperchat/ui";
import { useEffect, useRef, useState } from "react";
import { failure, type Outcome } from "../../../components/forms";
import { creatorApi, type CreatorRef, type ObsLinks, type ObsToken } from "./creator-api";
import { siblingOrigin } from "../../../lib/hosts";
import { API_ORIGIN } from "../../../lib/api";
import { when } from "./interactions";

export const GRACE_SECONDS = 60; // backend/app/obs/tokens.py: a replaced link keeps working this long

/** No clear refusal (no answer, a server error or an unreadable one): the server may have made the link anyway. */
const maybeMade = (error: { kind: string; status?: number }) =>
  !(error.kind === "unauthorized" || (error.kind === "http" && error.status! >= 400 && error.status! < 500));
const UNSURE: Outcome = {
  tone: "error",
  text:
    `HyperChat could not confirm the new link. One may have been made anyway: if so, the old link stops working ` +
    `within ${GRACE_SECONDS} seconds. Check "Your links" below and make another link if needed.`,
};

/**
 * The creator's OBS links. They are secrets: anyone with one can play this creator's alerts. A link is answered by the
 * create call, and again by the reveal call for its owner (recorded and limited by the server); it is kept only in this
 * view's memory while it is open, hidden until the creator asks, and never put in a page URL, browser storage or a log.
 * The list shows each link's state and use, never the link.
 */
export function ObsLinksView({ creator }: { creator: CreatorRef }) {
  const [tokens, setTokens] = useState<ObsToken[] | null>(null);
  const [problem, setProblem] = useState<Outcome>(null);
  const [asked, setAsked] = useState(0);
  const [fresh, setFresh] = useState<ObsLinks | null>(null);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const running = useRef(false);

  useEffect(() => {
    let live = true;
    void creatorApi.obsTokens(creator.id).then((r) => {
      if (!live) return;
      if (!r.ok) return setProblem(failure(r));
      setTokens(r.data.tokens); // a problem from making a link stays on screen; each attempt clears it first
    });
    return () => {
      live = false;
    };
  }, [creator.id, asked]);

  const active = (tokens ?? []).filter((t) => t.state === "active");

  async function create() {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setProblem(null);
    const r = await creatorApi.createObsToken(creator.id);
    running.current = false;
    setBusy(false);
    setConfirming(false);
    setAsked((n) => n + 1); // read the list again in every case: a failed answer may still have made a link
    if (!r.ok) return setProblem(maybeMade(r.error) ? UNSURE : failure(r));
    setFresh(r.data);
  }

  return (
    <div className="space-y-8">
      <section aria-labelledby="obs-heading" className="space-y-3">
        <h2 id="obs-heading" className="text-lg font-semibold">
          OBS link
        </h2>
        <p className="text-sm text-muted-foreground">
          Add the link to OBS as a Browser Source to play alerts on stream. Keep it private: anyone with it
          can play your alerts. If this creator account was moved to you, make a new link: the previous owner
          may still have the old one.
        </p>
        {fresh ? (
          <FreshLinks
            links={fresh}
            title={
              fresh.token.can_show
                ? "Your new OBS link is ready."
                : "Your new OBS link is ready. It will not be shown again."
            }
            replaced={fresh.previous_tokens_revoking > 0}
            onDone={() => setFresh(null)}
          />
        ) : confirming ? (
          <div className="space-y-2 rounded-md border border-border p-3 text-sm">
            <p>
              A new link replaces the one in OBS now: the old one stops working {GRACE_SECONDS} seconds after
              you make the new one. Put the new link in OBS straight away.
            </p>
            <div className="flex gap-2">
              <Button type="button" size="sm" disabled={busy} onClick={() => void create()}>
                Make a new link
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
          </div>
        ) : (
          <Button
            type="button"
            variant="secondary"
            disabled={busy || tokens === null}
            onClick={() => (active.length ? setConfirming(true) : void create())}
          >
            {active.length ? "Make a new link…" : "Make an OBS link"}
          </Button>
        )}
        {problem && <Alert tone={problem.tone}>{problem.text}</Alert>}
      </section>
      <section aria-labelledby="links-heading" className="space-y-3">
        <h2 id="links-heading" className="text-lg font-semibold">
          Your links
        </h2>
        {tokens && tokens.length === 0 && <p className="text-muted-foreground">No OBS link yet.</p>}
        {tokens && tokens.length > 0 && (
          <ul className="divide-y divide-border rounded-md border border-border">
            {tokens.map((t) => (
              <TokenRow
                key={`${t.id}:${t.state}`}
                creator={creator}
                token={t}
                onRevoked={() => setAsked((n) => n + 1)}
              />
            ))}
          </ul>
        )}
      </section>
    </div>
  );
}

const TOKEN = /^obs_[0-9a-f]{64}$|^[A-Za-z0-9_-]{16,200}$/; // the overlay's own check (overlay-api.ts)

/**
 * The overlay host's three Browser Sources (phase 4), for the new link's token. The token is taken from the player
 * URL's #fragment, never from the Media Source query, and goes into each overlay URL's fragment the same way. None
 * when this host has no overlay twin (siblingOrigin) or the player URL carries no well-formed token.
 */
export function overlayLinks(playerUrl: string): [string, string, string][] {
  const overlay = siblingOrigin(window.location.origin, "overlay");
  let token: string | null = null;
  try {
    token = new URLSearchParams(new URL(playerUrl).hash.slice(1)).get("token");
  } catch {
    return [];
  }
  if (!overlay || !token || !TOKEN.test(token)) return [];
  const link = (view: string) => `${overlay}/${view}#token=${token}`;
  return [
    ["Alerts overlay link", link("alerts"), "A Browser Source that shows each alert while the sound plays."],
    ["Goal overlay link", link("goal"), "A Browser Source with your goal's progress bar."],
    ["Leaderboard overlay link", link("leaderboard"), "A Browser Source with your top supporter."],
  ];
}

type Urls = Pick<ObsLinks, "player_url" | "media_source_url">;

/** A link's URLs, hidden until asked for, copied without ever being shown if the creator prefers. */
function FreshLinks({
  links,
  title,
  replaced = false,
  onDone,
}: {
  links: Urls;
  title: string;
  replaced?: boolean;
  onDone: () => void;
}) {
  const [shown, setShown] = useState(false);
  const [copied, setCopied] = useState<string | null>(null);

  async function copy(label: string, text: string) {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(label);
    } catch {
      setCopied(null);
      setShown(true); // the clipboard is not available: show it so it can be copied by hand
    }
  }

  // FI-3: the two player links first; the overlays are extras in their own section.
  const primary: [string, string, string][] = [
    [
      "Browser Source link",
      links.player_url,
      "Use this one for alert sound. In OBS: Sources, +, Browser, and paste it as the URL.",
    ],
    [
      "Media Source link",
      links.media_source_url,
      "Instead of the Browser Source link, for an OBS Media Source that only plays audio. It does not work in a Browser Source.",
    ],
  ];
  const overlays = overlayLinks(links.player_url);
  const row = ([label, url, hint]: [string, string, string]) => (
    <div key={label} className="space-y-1">
      <p className="font-medium">{label}</p>
      {shown ? (
        <code className="block break-all rounded-md border border-border bg-muted p-2 text-xs">{url}</code>
      ) : (
        <p className="text-muted-foreground">Hidden.</p>
      )}
      <p className="text-xs text-muted-foreground">{hint}</p>
      <Button type="button" size="sm" variant="secondary" onClick={() => void copy(label, url)}>
        Copy {label.toLowerCase()}
      </Button>
    </div>
  );
  return (
    <div className="space-y-3 rounded-md border border-border p-4 text-sm">
      <p className="font-medium">{title}</p>
      {replaced && (
        <p className="text-muted-foreground">The previous link stops working in {GRACE_SECONDS} seconds.</p>
      )}
      <section aria-label="Main links" className="space-y-3">
        {primary.map(row)}
      </section>
      {overlays.length > 0 && (
        <section aria-label="Optional overlays" className="space-y-3 border-t border-border pt-3">
          <h3 className="font-medium">Optional overlays</h3>
          <p className="text-xs text-muted-foreground">
            Extra Browser Sources that show things on stream. None of them is needed for alert sound.
          </p>
          {overlays.map(row)}
        </section>
      )}
      <div aria-live="polite" className="text-xs">
        {copied && `${copied} copied.`}
      </div>
      <div className="flex gap-2">
        <Button type="button" size="sm" variant="secondary" onClick={() => setShown((s) => !s)}>
          {shown ? "Hide links" : "Show links"}
        </Button>
        <Button type="button" size="sm" onClick={onDone}>
          Done
        </Button>
      </div>
    </div>
  );
}

/** Q-126: refusals a fresh Google sign-in answers (backend/app/obs/service.py REVEAL_REFUSALS). */
const GOOGLE_CONFIRM = new Set([
  "obs_link_google_confirmation_required",
  "obs_link_confirmation_used",
  "obs_link_confirmation_not_yours",
  "obs_link_confirmation_invalid",
  "obs_link_auth_time_stale",
]);

const RESULT_PARAM = "obs_link_confirm";
const AGAIN = 'Choose "Get this link again" to start over.';
/** What the API's callback put in the address (backend/app/routers/obs.py google_confirmation_callback). */
const CONFIRM_RESULTS: Record<string, string> = {
  invalid_state: `The Google confirmation expired or was started in another browser. ${AGAIN}`,
  google_cancelled: `The Google confirmation was cancelled. ${AGAIN}`,
  auth_time_stale:
    "Your Google sign-in is more than 5 minutes old. Sign out of Google, sign in again, then confirm again.",
  auth_time_missing: "Google did not say when you signed in, so the link cannot be shown.",
  auth_time_invalid: "Google's sign-in time could not be read, so the link cannot be shown.",
  auth_time_in_future: "Google's sign-in time is in the future, so the link cannot be shown.",
  not_the_owners_google_account: `That is not the Google account linked to this creator page's owner. ${AGAIN}`,
  google_email_not_verified: "That Google account's email address is not verified with Google.",
};

/** The result of a Google confirmation the browser just came back from, or null: a fixed text, never the value. */
export function googleConfirmResult(): { tone: "info" | "error"; text: string; stale?: boolean } | null {
  const result = new URLSearchParams(window.location.search).get(RESULT_PARAM);
  if (result === null) return null;
  if (result === "done")
    return {
      tone: "info",
      text: 'Confirmed with Google. Choose "Get this link again" on the same creator page within 5 minutes.',
    };
  return {
    tone: "error",
    text: Object.hasOwn(CONFIRM_RESULTS, result)
      ? CONFIRM_RESULTS[result]!
      : `Google could not confirm your sign-in. ${AGAIN}`,
    stale: result === "auth_time_stale",
  };
}

/** Takes the result out of the address, so that a reload or a bookmark does not show it again. */
export function forgetGoogleConfirmResult() {
  if (!new URLSearchParams(window.location.search).has(RESULT_PARAM)) return;
  const url = new URL(window.location.href);
  url.searchParams.delete(RESULT_PARAM);
  window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
}

/** Google, then back to the dashboard: a full navigation (the API sets the confirmation, HttpOnly, for 5 minutes). */
export const googleConfirmUrl = (creator: string) =>
  `${API_ORIGIN}/api/v1/dashboard/streamers/${encodeURIComponent(creator)}/obs-tokens/confirm/google`;

const STATE_LABEL: Record<string, string> = {
  active: "In use",
  revoking: "Stops working soon",
  revoked: "Revoked",
  expired: "Expired",
  inactive: "Switched off",
};

function TokenRow({
  creator,
  token,
  onRevoked,
}: {
  creator: CreatorRef;
  token: ObsToken;
  onRevoked: () => void;
}) {
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [outcome, setOutcome] = useState<Outcome>(null);
  const [links, setLinks] = useState<Urls | null>(null);
  const [google, setGoogle] = useState(false);

  async function reveal() {
    if (busy) return;
    setBusy(true);
    setOutcome(null);
    const r = await creatorApi.revealObsLink(creator.id, token.id);
    setBusy(false);
    setGoogle(!r.ok && r.error.kind === "http" && GOOGLE_CONFIRM.has(r.error.code ?? ""));
    if (!r.ok) return setOutcome(failure(r));
    setLinks(r.data);
  }

  async function revoke() {
    if (busy) return;
    setBusy(true);
    const r = await creatorApi.revokeObsToken(creator.id, token.id);
    setBusy(false);
    if (!r.ok) return setOutcome(failure(r));
    onRevoked();
  }

  return (
    <li className="space-y-1 px-4 py-3 text-sm">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-medium">{STATE_LABEL[token.state] ?? token.state}</span>
        <span className="text-xs text-muted-foreground">
          {token.created_at ? `Made ${when(token.created_at)}` : ""}
          {token.last_used_at ? ` · last used ${when(token.last_used_at)}` : " · never used"}
          {token.usage_count > 0 && ` · used ${token.usage_count} time${token.usage_count === 1 ? "" : "s"}`}
        </span>
      </div>
      {token.state === "active" &&
        (confirming ? (
          <div className="space-y-2">
            <p>Revoking stops this link at once: alerts stop playing in OBS until you add a new link.</p>
            <div className="flex gap-2">
              <Button
                type="button"
                size="sm"
                variant="destructive"
                disabled={busy}
                onClick={() => void revoke()}
              >
                Revoke this link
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
          </div>
        ) : (
          <div className="flex gap-2">
            {token.can_show && !links && (
              <Button
                type="button"
                size="sm"
                variant="secondary"
                disabled={busy}
                onClick={() => void reveal()}
              >
                Get this link again
              </Button>
            )}
            <Button type="button" size="sm" variant="secondary" onClick={() => setConfirming(true)}>
              Revoke…
            </Button>
          </div>
        ))}
      {links && <FreshLinks links={links} title="This is your OBS link." onDone={() => setLinks(null)} />}
      {outcome && <Alert tone={outcome.tone}>{outcome.text}</Alert>}
      {google && (
        <p>
          <a className="underline" href={googleConfirmUrl(creator.id)}>
            Confirm with Google
          </a>{" "}
          (a new Google sign-in within the last 5 minutes), then come back and get this link again.
        </p>
      )}
    </li>
  );
}
