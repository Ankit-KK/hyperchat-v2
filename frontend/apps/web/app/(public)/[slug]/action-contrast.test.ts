import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

// The creator page's main action colours, read from globals.css as shipped (tests run in apps/web).
const css = readFileSync(join(process.cwd(), "app", "globals.css"), "utf8");
const lum = (hex: string) => {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r! + 0.7152 * g! + 0.0722 * b!;
};
const ratio = (a: string, b: string) => {
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi! + 0.05) / (lo! + 0.05);
};

describe("the creator page's action button (.hc-action)", () => {
  it("keeps its label at 4.5:1 or more, at rest and on hover", () => {
    const rest = /\.hc-action \{\s*background-color: (#[0-9a-f]{6});\s*color: (#[0-9a-f]{6});/i.exec(css)!;
    const hover = /\.hc-action:hover:not\(:disabled\) \{\s*background-color: (#[0-9a-f]{6});/i.exec(css)!;
    expect(ratio(rest[2]!, rest[1]!)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(rest[2]!, hover[1]!)).toBeGreaterThanOrEqual(4.5);
  });
});
