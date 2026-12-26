import { afterEach, expect, it, vi } from "vitest";
import { creatorApi } from "../../(dashboard)/dashboard/creator-api";
import { donorApi } from "./donor-api";

afterEach(() => vi.unstubAllGlobals());

/** The API answers 422 when an identifier and an address come together, so each preview sends its one field only. */
it("asks for both previews by identifier, with no address", async () => {
  const bodies: unknown[] = [];
  vi.stubGlobal("fetch", async (input: Request | string, init?: RequestInit) => {
    bodies.push(await new Request(input, init).json());
    return Response.json({ url: "https://signed.example/x", expires_in: 60 });
  });
  await donorApi.preview("tsukii", "id-boom");
  await creatorApi.playSound("c1", "slot-1");
  expect(bodies).toEqual([{ sound_id: "id-boom" }, { slot_id: "slot-1" }]);
});
