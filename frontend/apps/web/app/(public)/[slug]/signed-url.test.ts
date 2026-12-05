import { describe, expect, it, vi } from "vitest";
import { ogImageSrc, pictureData, signedUrlExpired } from "./creator";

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

const base = "https://acct.r2.cloudflarestorage.com/media-bucket";
const signed = `${base}/creator-assets/x/logo/y.webp?X-Amz-Date=20261205T000000Z&X-Amz-Expires=86400&X-Amz-Signature=abc`;

describe("share card picture", () => {
  it("accepts a signed URL only under this bucket's S3 address", () => {
    expect(ogImageSrc(signed, base)).toBe(signed);
    expect(ogImageSrc(signed.replace("media-bucket", "other-bucket"), base)).toBeNull();
    expect(ogImageSrc(signed.replace("acct.", "evil."), base)).toBeNull();
  });
  it("is passed inline", async () => {
    const get = async () =>
      new Response(new Uint8Array([1, 2, 3]), { headers: { "content-type": "image/png" } });
    expect(await pictureData(signed, get)).toBe("data:image/png;base64,AQID");
  });
  it("is dropped on any failure without logging the URL", async () => {
    const logs: unknown[] = [];
    const spies = (["log", "warn", "error"] as const).map((level) =>
      vi.spyOn(console, level).mockImplementation((...args) => void logs.push(args)),
    );
    const expired = async () => new Response("denied", { status: 403 });
    const broken = async () => {
      throw new Error(`cannot load ${signed}`);
    };
    const webp = async () => new Response(new Uint8Array([1]), { headers: { "content-type": "image/webp" } });
    expect(await pictureData(signed, webp)).toBeNull();
    expect(await pictureData(signed, expired)).toBeNull();
    expect(await pictureData(signed, broken)).toBeNull();
    expect(await pictureData(null)).toBeNull();
    expect(logs).toEqual([]);
    spies.forEach((spy) => spy.mockRestore());
  });
});
