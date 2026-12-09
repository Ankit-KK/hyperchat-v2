"use client";

import { useState } from "react";
import { OverlayFrame, useFresh, useLive, useObs } from "../overlay";
import { colour, money, plain, type Leaderboard, type OverlaySettings } from "../overlay-api";

/**
 * The leaderboard widget: the top donor (decision D2 of the API: top donor only), from GET /obs/leaderboard. The
 * leaderboard-updated event has another shape (total_amount, latest), so it is a signal to read the GET again; the
 * creator's settings (colour, background) come from overlay-config and settings-updated. Hidden while the creator
 * has the widget off. One default style (leaderboard_overlay_id styles are not rebuilt here).
 */
export function LeaderboardOverlay() {
  const obs = useObs();
  const fresh = useFresh();
  const [board, setBoard] = useState<Leaderboard | null>(null);
  const [settings, setSettings] = useState<OverlaySettings | null>(null);

  function reread() {
    if (obs.kind !== "ready") return;
    void obs.api.leaderboard().then((r) => r.ok && setBoard(r.data));
    void obs.api.settings().then((r) => r.ok && setSettings(r.data));
  }
  useLive(
    obs,
    (api, session) =>
      (session.realtime
        ? [session.realtime.channels.leaderboard, session.realtime.channels.settings]
        : []
      ).map(api.channel),
    reread,
    (_channel, event, data) => {
      if (!fresh(data)) return;
      if (event === "settings-updated") setSettings((s) => ({ ...(s ?? {}), ...data }) as OverlaySettings);
      if (event === "leaderboard-updated" && obs.kind === "ready")
        void obs.api.leaderboard().then((r) => r.ok && setBoard(r.data));
    },
  );

  const top = board?.enabled ? board.top_donor : null;
  const background = settings?.leaderboard_bg_enabled !== false;
  return (
    <OverlayFrame obs={obs} label="HyperChat leaderboard">
      {top && (
        <section
          className={`w-fit max-w-md rounded-xl px-5 py-3 ${background ? "bg-black/75 shadow-lg" : ""}`}
        >
          <p className="text-xs uppercase tracking-wide opacity-80">Top supporter</p>
          <p className="text-xl font-bold" style={{ color: colour(settings?.brand_color) }}>
            {plain(top.name)}
          </p>
          <p className="text-lg">{money(top.total_amount_inr, "INR")}</p>
        </section>
      )}
    </OverlayFrame>
  );
}
