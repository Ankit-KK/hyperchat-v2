// The cross-spawn@7.1.2 exception to minimumReleaseAge (pnpm-workspace.yaml) expires: fail once it is no longer needed.
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

test("cross-spawn@7.1.2 release-age exclude is removed by 2026-12-13", () => {
  const workspace = readFileSync(new URL("../pnpm-workspace.yaml", import.meta.url), "utf8");
  const expired = Date.now() >= Date.parse("2026-12-13T00:00:00Z");
  assert.ok(
    !(expired && workspace.includes("cross-spawn@7.1.2")),
    "remove minimumReleaseAgeExclude cross-spawn@7.1.2 from pnpm-workspace.yaml: 7.1.2 now clears the 14-day gate",
  );
});
