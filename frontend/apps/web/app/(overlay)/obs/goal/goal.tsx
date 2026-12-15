"use client";

import { useState } from "react";
import { OverlayFrame, useFresh, useLive, useObs } from "../overlay";
import { colour, money, plain, type Goal } from "../overlay-api";

/**
 * The goal overlay: GET /public/streamers/{slug}/goal and the public {slug}-goal channel, whose goal-progress payload
 * has exactly the GET's shape, so it is applied as it comes (the public GET is cached for a minute; re-reading on
 * every event would show an older figure). The creator comes from the token's session, never from the URL. Nothing
 * shows while no goal is active. One default style (goal_overlay_id styles are not rebuilt here).
 */
export function GoalOverlay() {
  const obs = useObs();
  const fresh = useFresh();
  const [goal, setGoal] = useState<Goal | null>(null);

  useLive(
    obs,
    (_api, session) => [{ name: `${session.streamer.slug}-goal` }], // public: no authorization
    () => {
      if (obs.kind !== "ready") return;
      void obs.api.goal(obs.session.streamer.slug).then((r) => r.ok && setGoal(r.data));
    },
    (_channel, event, data) => {
      if (event === "goal-progress" && fresh(data)) setGoal(data as unknown as Goal);
    },
  );

  const target = goal?.target_amount_inr ?? 0;
  const progress = goal?.progress_inr ?? 0;
  const share = target > 0 ? Math.min(100, Math.max(0, (progress / target) * 100)) : 0;
  const accent = colour(goal?.brand_color);
  return (
    <OverlayFrame obs={obs} label="HyperChat goal">
      {goal?.active && target > 0 && (
        <section className="max-w-xl rounded-xl bg-black/75 px-5 py-4 shadow-lg">
          <div className="flex items-baseline justify-between gap-4">
            <p className="truncate text-xl font-bold">{plain(goal.name ?? "Goal")}</p>
            <p className="shrink-0 text-lg">
              {money(progress, "INR")} / {money(target, "INR")}
            </p>
          </div>
          <div
            role="progressbar"
            aria-label="Goal progress"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={Math.round(share)}
            className="mt-3 h-4 overflow-hidden rounded-full bg-white/20"
          >
            <div className="h-full rounded-full" style={{ width: `${share}%`, background: accent }} />
          </div>
        </section>
      )}
    </OverlayFrame>
  );
}
