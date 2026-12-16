import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";

// A form submitted before the page's script has loaded uses the browser's default, GET, which puts every field
// (a password, an email) in the address and in access logs. Every form here must say method="post".
const root = fileURLToPath(new URL(".", import.meta.url));
const sources = (dir: string): string[] =>
  readdirSync(dir, { withFileTypes: true }).flatMap((e) =>
    e.isDirectory()
      ? sources(join(dir, e.name))
      : /\.tsx$/.test(e.name) && !/\.test\.tsx$/.test(e.name)
        ? [join(dir, e.name)]
        : [],
  );

describe("forms", () => {
  it("never submit by GET, even before the page's script has loaded", () => {
    const tags = sources(root).flatMap((file) =>
      [...readFileSync(file, "utf8").matchAll(/<form\b[^>]*>/g)].map((m) => ({ file, tag: m[0] })),
    );
    expect(tags.length).toBeGreaterThan(0);
    expect(tags.filter(({ tag }) => !/\bmethod="post"/.test(tag))).toEqual([]);
  });
});
