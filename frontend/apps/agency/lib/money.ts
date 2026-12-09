/** A currency's minor-unit digits (INR 2, JPY 0), as the browser's own currency data has them. */
export function decimalsOf(currency: string): number {
  try {
    return new Intl.NumberFormat("en", { style: "currency", currency }).resolvedOptions()
      .maximumFractionDigits!;
  } catch {
    return 2;
  }
}

/** "12500.5" in INR -> 1250050, by string arithmetic (never floats); null when not a plain positive amount. */
export function toMinor(amount: string, currency: string): number | null {
  const d = decimalsOf(currency);
  const match = /^(\d{1,15})(?:\.(\d+))?$/.exec(amount.trim());
  if (!match || (match[2] ?? "").length > d) return null;
  const minor = Number(match[1]! + (match[2] ?? "").padEnd(d, "0"));
  return minor >= 1 && Number.isSafeInteger(minor) ? minor : null;
}

/** 1250050 in INR -> "12500.50 INR". */
export function major(minor: number, currency: string): string {
  const d = decimalsOf(currency);
  const digits = String(Math.abs(minor)).padStart(d + 1, "0");
  const whole = d ? `${digits.slice(0, -d)}.${digits.slice(-d)}` : digits;
  return `${minor < 0 ? "-" : ""}${whole} ${currency}`;
}
