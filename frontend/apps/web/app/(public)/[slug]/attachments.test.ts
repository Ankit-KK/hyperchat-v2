import { describe, expect, it } from "vitest";
import { buyableSounds } from "./attachments";

const B = "https://acct.r2.cloudflarestorage.com/media";
const s = (path: string, name = path) => ({ audio_url: `${B}/${path}`, display_name: name, thumb_url: null });

describe("buyableSounds", () => {
  it("is the library when the board is off", () => {
    expect(buyableSounds([s("hypersounds/a.mp3")], null)).toEqual([s("hypersounds/a.mp3")]);
  });

  it("keeps the board's library sounds in its order and names, by object key, and drops everything else", () => {
    const library = [s("hypersounds/a.mp3"), s("hypersounds/b%20c.mp3")];
    const board = [
      s("hypersounds/b c.mp3", "B"), // stored unencoded: the same object
      s("soundboards/tsukii/own.mp3", "Own"),
      s("hypersounds/z.mp3", "Gone"),
      { audio_url: "not a url", display_name: "Bad", thumb_url: null },
    ];
    expect(buyableSounds(library, board).map((x) => x.display_name)).toEqual(["B"]);
  });
});
