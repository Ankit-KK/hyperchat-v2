import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { PHONE, ROOMY } from "./phone";

describe("the phone rule", () => {
  const css = readFileSync(join(__dirname, "../../globals.css"), "utf8");
  it("is the same in CSS and in usePhone", () => {
    expect(css).toContain(`@custom-variant phone {
  @media ${PHONE} {`);
    expect(css).toContain(`@custom-variant roomy {
  @media ${ROOMY} {`);
    // The plain rules use the same lists: the sticky Send bar and the scene's roomy layout.
    expect(css).toContain(`@media ${PHONE} {
  .hc-sticky-action`);
    expect(css).toContain(`@media ${ROOMY} {
  .hc-creator`);
  });
  it("treats landscape phones as phones and short desktop windows as roomy", () => {
    // Evaluate both media query lists for a size (width, height): the two must never both match or both miss.
    const matches = (query: string, w: number, h: number) =>
      query.split(", ").some((part) =>
        [...part.matchAll(/\((min|max)-(width|height): (\d+)px\)/g)].every(([, m, dim, v]) => {
          const x = dim === "width" ? w : h;
          return m === "min" ? x >= Number(v) : x <= Number(v);
        }),
      );
    for (const [w, h, phone] of [
      [320, 568, true],
      [375, 667, true],
      [430, 932, true],
      [844, 390, true],
      [932, 430, true],
      [768, 1024, false],
      [1024, 768, false],
      [1280, 500, false],
      [1440, 900, false],
      [667, 375, true],
    ] as const) {
      expect(matches(PHONE, w, h), `${w}x${h}`).toBe(phone);
      expect(matches(ROOMY, w, h), `${w}x${h}`).toBe(!phone);
    }
  });
});
