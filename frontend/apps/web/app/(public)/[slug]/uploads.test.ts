import { describe, expect, it } from "vitest";
import type { Creator } from "./creator";
import { imageProblem, MEDIA_MAX_BYTES, mediaLimitBytes, voiceMaxSeconds } from "./uploads";

describe("upload rules (as backend/app/uploads and payments/rules.py)", () => {
  it("gives the highest voice tier the amount reaches, else the lowest", () => {
    const tiers = [
      { min_amount: 150, max_duration_seconds: 30 },
      { min_amount: 50, max_duration_seconds: 15 },
      { min_amount: 500, max_duration_seconds: 60 },
    ];
    expect(voiceMaxSeconds(tiers, 600)).toBe(60);
    expect(voiceMaxSeconds(tiers, 150)).toBe(30);
    expect(voiceMaxSeconds(tiers, 10)).toBe(15);
    expect(voiceMaxSeconds([], 100)).toBeNull();
  });

  it("caps the creator's picture limit at the platform's, and 0 means off", () => {
    const c = (mb: number | null) => ({ media_max_file_size_mb: mb }) as Creator;
    expect(mediaLimitBytes(c(null))).toBe(MEDIA_MAX_BYTES);
    expect(mediaLimitBytes(c(50))).toBe(MEDIA_MAX_BYTES);
    expect(mediaLimitBytes(c(2.5))).toBe(2.5 * 1024 * 1024);
    expect(mediaLimitBytes(c(0))).toBe(0);
  });

  it("takes only the API's picture types, within the limit and not empty", () => {
    const f = (type: string, size: number) => new File([new Uint8Array(size)], "x", { type });
    expect(imageProblem(f("image/gif", 10), 100)).toBeNull();
    expect(imageProblem(f("image/svg+xml", 10), 100)).toMatch(/JPG, PNG, WebP or GIF/);
    expect(imageProblem(f("image/png", 101), 100)).toMatch(/too large/);
    expect(imageProblem(f("image/png", 0), 100)).toMatch(/empty/);
  });
});
