import { describe, expect, it } from "vitest";
import { signedUrlExpired } from "./creator";

const url = "https://acct.r2.cloudflarestorage.com/b/k.webp?X-Amz-Date=20261205T000000Z&X-Amz-Expires=86400";
const issued = Date.UTC(2026, 11, 5);

describe("signedUrlExpired", () => {
  it("is false while the URL has more than a minute left", () => {
    expect(signedUrlExpired(url, issued)).toBe(false);
    expect(signedUrlExpired(url, issued + 86_000_000)).toBe(false);
  });
  it("is true from the last minute on", () => {
    expect(signedUrlExpired(url, issued + 86_340_000)).toBe(true);
    expect(signedUrlExpired(url, issued + 90_000_000)).toBe(true);
  });
  it("is false for anything unsigned", () => {
    for (const other of [null, undefined, "", "/assets/x.png", "https://example.com/a.png"]) {
      expect(signedUrlExpired(other, issued)).toBe(false);
    }
  });
});
