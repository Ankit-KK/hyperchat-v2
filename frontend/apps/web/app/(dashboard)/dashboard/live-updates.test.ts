// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

type Result = { ok: true; status: number; data: unknown } | { ok: false; error: unknown };
const calls: { name: string; args: unknown[] }[] = [];
let answers: Record<string, (...args: unknown[]) => Result> = {};
vi.mock("./creator-api", () => ({
  creatorApi: Object.fromEntries(
    ["realtime", "pusherAuth"].map((name) => [
      name,
      async (...args: unknown[]) => {
        calls.push({ name, args });
        return answers[name]!(...args);
      },
    ]),
  ),
}));
const { connectLive } = await import("./live-updates");

const CHANNEL = "private-dashboard-tsukii-s1";
class FakeSocket {
  static all: FakeSocket[] = [];
  sent: unknown[] = [];
  closed = false;
  onmessage: ((m: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor(public url: string) {
    FakeSocket.all.push(this);
  }
  send(text: string) {
    this.sent.push(JSON.parse(text));
  }
  close() {
    this.closed = true;
    this.onclose?.();
  }
  receive(msg: object) {
    this.onmessage?.({ data: JSON.stringify(msg) });
  }
}
const flush = () => new Promise((r) => setTimeout(r, 0));

beforeEach(() => {
  calls.length = 0;
  FakeSocket.all = [];
  answers = {
    realtime: () => ({
      ok: true,
      status: 200,
      data: {
        key: "abc123",
        cluster: "ap2",
        auth_endpoint: "/api/v1/realtime/pusher/auth",
        channel: CHANNEL,
      },
    }),
    pusherAuth: () => ({ ok: true, status: 200, data: { auth: "abc123:sig" } }),
  };
});
afterEach(() => vi.useRealTimers());

async function connected() {
  const changes = vi.fn();
  const states: string[] = [];
  const stop = connectLive("c1", changes, (s) => states.push(s), FakeSocket as never);
  await flush();
  const ws = FakeSocket.all[0]!;
  ws.receive({ event: "pusher:connection_established", data: JSON.stringify({ socket_id: "123.456" }) });
  await flush();
  return { ws, changes, states, stop };
}

describe("live updates", () => {
  it("authorizes this session's channel through the API and subscribes with the answer", async () => {
    const { ws, states, changes } = await connected();
    expect(ws.url).toBe(
      "wss://ws-ap2.pusher.com/app/abc123?protocol=7&client=hyperchat-dashboard&version=1.0&flash=false",
    );
    expect(calls.find((c) => c.name === "pusherAuth")!.args).toEqual(["123.456", CHANNEL]);
    expect(ws.sent).toEqual([{ event: "pusher:subscribe", data: { channel: CHANNEL, auth: "abc123:sig" } }]);
    ws.receive({ event: "pusher_internal:subscription_succeeded", channel: CHANNEL, data: "{}" });
    expect(states).toEqual(["connecting", "live"]);
    expect(changes).toHaveBeenCalledTimes(1); // what happened before the subscription is read once
  });

  it("reports only the dashboard's events on its own channel, and answers pings", async () => {
    const { ws, changes } = await connected();
    ws.receive({ event: "new-donation", channel: CHANNEL, data: "{}" });
    ws.receive({ event: "donation-updated", channel: CHANNEL, data: "{}" });
    ws.receive({ event: "new-donation", channel: "private-other", data: "{}" });
    ws.receive({ event: "settings-changed", channel: CHANNEL, data: "{}" });
    expect(changes).toHaveBeenCalledTimes(2);
    ws.receive({ event: "pusher:ping", data: "{}" });
    expect(ws.sent.at(-1)).toEqual({ event: "pusher:pong", data: {} });
  });

  it("is off without realtime, opens no socket, and asks again later (a dropped network recovers)", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    let reads = 0;
    answers.realtime = () =>
      ++reads === 1
        ? { ok: false, error: { kind: "network", error: "The API could not be reached" } }
        : {
            ok: true,
            status: 200,
            data: { key: "abc123", cluster: "ap2", auth_endpoint: "/x", channel: CHANNEL },
          };
    const states: string[] = [];
    connectLive("c1", vi.fn(), (s) => states.push(s), FakeSocket as never);
    await vi.advanceTimersByTimeAsync(0);
    expect(states).toEqual(["connecting", "off"]);
    expect(FakeSocket.all).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(5_000);
    expect(reads).toBe(2);
    expect(FakeSocket.all).toHaveLength(1);
  });

  it("closes when the channel is refused, reports off, and tries again later", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    answers.pusherAuth = () => ({
      ok: false,
      error: { kind: "http", status: 403, error: "Forbidden", code: null },
    });
    const states: string[] = [];
    connectLive("c1", vi.fn(), (s) => states.push(s), FakeSocket as never);
    await vi.advanceTimersByTimeAsync(0);
    FakeSocket.all[0]!.receive({
      event: "pusher:connection_established",
      data: JSON.stringify({ socket_id: "1.2" }),
    });
    await vi.advanceTimersByTimeAsync(0);
    expect(FakeSocket.all[0]!.closed).toBe(true);
    expect(states.at(-1)).toBe("off");
    await vi.advanceTimersByTimeAsync(5_000);
    expect(FakeSocket.all).toHaveLength(2);
  });

  it("stops for good when the view goes away", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const stop = connectLive("c1", vi.fn(), vi.fn(), FakeSocket as never);
    await vi.advanceTimersByTimeAsync(0);
    stop();
    expect(FakeSocket.all[0]!.closed).toBe(true);
    await vi.advanceTimersByTimeAsync(120_000);
    expect(FakeSocket.all).toHaveLength(1);
  });
});
