import { describe, expect, it, vi } from "vitest";

const refusal = (status: number, code: string | null) => ({
  ok: false,
  error: { kind: "http", status, error: "refused", code },
});
const get = vi.fn();
vi.mock("../../../lib/browser-api", () => ({ browserApi: { get } }));
const { creatorApi, legalApi, onLegalBlock } = await import("./creator-api");

describe("the legal gate's one choke point (creator-api.ts)", () => {
  it("tells the dashboard on a creator route's legal refusal, and only then", async () => {
    const seen = vi.fn();
    const stop = onLegalBlock(seen);
    get.mockResolvedValueOnce(refusal(403, "legal_acceptance_required"));
    await creatorApi.settings("c1");
    get.mockResolvedValueOnce(refusal(503, "legal_registry_unavailable"));
    await creatorApi.stats("c1");
    expect(seen).toHaveBeenCalledTimes(2);
    get.mockResolvedValueOnce(refusal(403, "forbidden"));
    await creatorApi.settings("c1");
    get.mockResolvedValueOnce(refusal(503, "legal_registry_unavailable"));
    await legalApi.status(); // the legal screen's own read is shown there, never re-announced
    expect(seen).toHaveBeenCalledTimes(2);
    stop();
    get.mockResolvedValueOnce(refusal(403, "legal_acceptance_required"));
    await creatorApi.settings("c1");
    expect(seen).toHaveBeenCalledTimes(2);
  });
});
