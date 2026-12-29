// @vitest-environment jsdom
import { expect, it, vi } from "vitest";

const put = vi.hoisted(() =>
  vi.fn<(...args: unknown[]) => Promise<unknown>>(async () => ({ ok: true, status: 200, data: {} })),
);
vi.mock("../../../lib/browser-api", () => ({ browserApi: { put } }));
const { creatorApi } = await import("./creator-api");

const file = new File([new Uint8Array(10)], "f", { type: "image/png" });

it("sends the background's framing as the API's four query values, and none for a profile picture", async () => {
  await creatorApi.uploadImage("c1", "background", file, {
    crop_x: 0,
    crop_y: 375,
    crop_width: 4000,
    crop_height: 2250,
  });
  await creatorApi.uploadImage("c1", "profile", file);
  expect(put.mock.calls[0]).toMatchObject([
    "/api/v1/streamers/{streamer}/images/background",
    undefined,
    {
      query: { crop_x: "0", crop_y: "375", crop_width: "4000", crop_height: "2250" },
      raw: { body: file, type: "image/png" },
    },
  ]);
  expect(put.mock.calls[1]![0]).toBe("/api/v1/streamers/{streamer}/images/profile");
  expect(put.mock.calls[1]![2]).not.toHaveProperty("query");
});
