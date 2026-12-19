"use client";

import { useEffect, useState } from "react";
import { Alert } from "@hyperchat/ui";
import { ops, outcomeOf, type AlertDelivery, type Ctx } from "../lib/admin";
import { when } from "./applications";

const REFRESH_MS = 60_000;
const SILENT_MS = 5 * 60_000; // the delivery process reports every cycle (30 s)

/** What is wrong with alert delivery now, in plain sentences; empty when people are being told. */
export function deliveryProblems(d: AlertDelivery, now: number): string[] {
  const out: string[] = [];
  if (d.failing_since)
    out.push(`Discord has refused or missed alerts since ${when(d.failing_since)} (${d.last_error}).`);
  if (!d.last_active_at) out.push("The alert delivery process has never run.");
  else if (now - Date.parse(d.last_active_at) > SILENT_MS)
    out.push(`The alert delivery process has been silent since ${when(d.last_active_at)}.`);
  if (out.length && d.waiting) out.push(`Waiting: ${d.waiting}, of which critical: ${d.waiting_critical}.`);
  if (d.needs_manual_resolution)
    out.push(
      `Critical alerts that reached nobody for 7 days and need the owner's decision: ${d.needs_manual_resolution}.`,
    );
  return out;
}

/** On every admin screen: alerts are recorded but nobody is being told, or a critical one waits for the owner. */
export function AlertDeliveryBanner({ ctx }: { ctx: Ctx }) {
  const [problems, setProblems] = useState<string[]>([]);
  useEffect(() => {
    let live = true;
    const read = () =>
      void ops.alertDelivery().then((r) => {
        if (!live) return;
        const o = outcomeOf(r);
        if (o.kind === "signedOut" || o.kind === "passkey") return ctx.recheck();
        setProblems(r.ok ? deliveryProblems(r.data, Date.now()) : ["Alert delivery could not be checked."]);
      });
    read();
    const timer = setInterval(read, REFRESH_MS);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [ctx]);
  if (!problems.length) return null;
  return (
    <Alert tone="error">
      <strong>Operator alerts need attention.</strong> {problems.join(" ")} See Operations, Alerts.
    </Alert>
  );
}
