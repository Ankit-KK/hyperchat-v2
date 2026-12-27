/** The creator platform-fee form (backend POST .../fee-rates, 7.12): what was typed, as the API takes it. */
export type FeeBody = { fee_bp: number; effective_from: string | null; reason: string };

export function feeBody(input: {
  percent: string;
  from: string; // a datetime-local value, the administrator's own time; empty means now
  reason: string;
}): { ok: true; body: FeeBody } | { ok: false; text: string } {
  const percent = input.percent.trim();
  if (!/^\d{1,3}(\.\d{1,2})?$/.test(percent) || Number(percent) > 100)
    return { ok: false, text: "Give the fee as a percentage from 0 to 100, with at most two decimals." };
  const reason = input.reason.replace(/\s+/g, " ").trim();
  if (reason.length < 10 || reason.length > 500)
    return { ok: false, text: "Give the reason in 10 to 500 characters." };
  const at = input.from ? new Date(input.from) : null;
  if (at && Number.isNaN(at.getTime())) return { ok: false, text: "That date and time cannot be read." };
  return {
    ok: true,
    body: { fee_bp: Math.round(Number(percent) * 100), effective_from: at ? at.toISOString() : null, reason },
  };
}

/** Basis points as a percentage: 1250 is "12.5". */
export const percentOf = (bp: number) => String(bp / 100);
