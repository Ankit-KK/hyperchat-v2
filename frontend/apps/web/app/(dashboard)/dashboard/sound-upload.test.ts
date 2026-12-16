// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const posts: { path: string; body: unknown }[] = [];
let ticket: unknown;
vi.mock("../../../lib/browser-api", () => ({
  browserApi: {
    post: async (path: string, body: unknown) => {
      posts.push({ path, body });
      return path.endsWith("/uploads") ? ticket : { ok: true, status: 201, data: { slot_id: "s1" } };
    },
  },
}));
const { creatorApi } = await import("./creator-api");

const PUT_URL = "https://acct.r2.cloudflarestorage.com/bucket/soundboards/tsukii/k?X-Amz-Signature=secret";
const file = (type: string) => new File([new Uint8Array(10)], "f", { type });
const puts: { url: string; init: RequestInit }[] = [];

beforeEach(() => {
  posts.length = 0;
  puts.length = 0;
  let n = 0;
  ticket = undefined;
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    puts.push({ url, init });
    return new Response(null, { status: 200 });
  });
  ticket = {
    get ok() {
      return true;
    },
    status: 201,
    get data() {
      n += 1;
      return {
        upload_url: PUT_URL,
        key: `soundboards/tsukii/k${n}`,
        required_headers: { "Content-Type": "audio/mpeg" },
        expires_in: 300,
      };
    },
  };
});
afterEach(() => vi.unstubAllGlobals());

describe("soundboard upload", () => {
  it("asks for a ticket, PUTs the file with exactly the signed headers and no cookies, then confirms the keys", async () => {
    const audio = file("audio/mpeg");
    const r = await creatorApi.addSound("c1", { display_name: "Boom", audio, image: file("image/png") });
    expect(r.ok).toBe(true);
    expect(posts[0]).toEqual({
      path: "/api/v1/dashboard/streamers/{streamer}/soundboard/uploads",
      body: { kind: "audio", content_type: "audio/mpeg", content_length: 10 },
    });
    expect(puts[0]!.url).toBe(PUT_URL);
    expect(puts[0]!.init).toMatchObject({
      method: "PUT",
      body: audio,
      credentials: "omit",
      headers: { "Content-Type": "audio/mpeg" },
    });
    expect(posts.at(-1)!.path).toBe("/api/v1/dashboard/streamers/{streamer}/soundboard/slots");
    expect((posts.at(-1)!.body as { display_name: string }).display_name).toBe("Boom");
  });

  it("stops at a failed PUT, once, without confirming anything", async () => {
    vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
      puts.push({ url, init });
      return new Response(null, { status: 403 });
    });
    const r = await creatorApi.addSound("c1", {
      display_name: "Boom",
      audio: file("audio/mpeg"),
      image: file("image/png"),
    });
    expect(r).toEqual({
      ok: false,
      error: { kind: "network", error: "The file did not reach storage. Please try again." },
    });
    expect(puts).toHaveLength(1);
    expect(posts.map((p) => p.path)).toEqual(["/api/v1/dashboard/streamers/{streamer}/soundboard/uploads"]);
  });
});
