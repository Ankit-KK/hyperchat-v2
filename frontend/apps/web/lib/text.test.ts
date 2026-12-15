import { describe, expect, it } from "vitest";
import { plain } from "./text";

describe("plain", () => {
  it("decodes the five entities the API writes, &amp; last", () => {
    expect(plain("&lt;b&gt; &quot;x&quot; &#x27;y&#x27; a &amp; b")).toBe(`<b> "x" 'y' a & b`);
    expect(plain("&amp;lt;")).toBe("&lt;"); // the text the donor typed, not a tag
    expect(plain("plain")).toBe("plain");
  });
});
