import { describe, expect, it } from "vitest";
import { buyableSounds } from "./attachments";

const s = (sound_id: string | null, display_name = String(sound_id)) => ({
  sound_id,
  display_name,
  thumb_url: null,
});

describe("buyableSounds", () => {
  it("is the library's sounds that can be named when there is no board", () => {
    expect(buyableSounds([s("a"), s(null)], null)).toEqual([s("a")]);
  });

  it("is what the API marks buyable on the board, in its order; the library does not matter then", () => {
    const board = [
      { ...s("b", "B"), buyable: true },
      { ...s("own"), buyable: false }, // a creator's own sound has an identifier but is not sold
      { ...s(null), buyable: true },
      { ...s("a", "A"), buyable: true },
    ];
    expect(buyableSounds([], board).map((x) => x.sound_id)).toEqual(["b", "a"]);
  });
});
