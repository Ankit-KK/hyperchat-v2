"use client";

/**
 * overlay. host root. The OBS views are /alerts, /goal and /leaderboard (phase 4, overlay.tsx), each reading its OBS
 * token from the URL fragment; this page shows nothing and never uses the session.
 */
export default function OverlayShell() {
  return <main aria-label="HyperChat overlay" className="min-h-screen bg-transparent" />;
}
