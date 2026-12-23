// @vitest-environment jsdom
import { act, cleanup, render, screen } from "@testing-library/react";
import axe from "axe-core";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { forgetToken, takeToken } from "./overlay-api";

const TOKEN = `obs_${"ab".repeat(32)}`;
const SLUG = "tsukii";
const CH = {
  alerts: `private-${SLUG}-alerts-t1111111111111111`,
  audio: `private-${SLUG}-audio-t1111111111111111`,
  settings: `private-${SLUG}-settings-t1111111111111111`,
  leaderboard: `private-${SLUG}-leaderboard-t1111111111111111`,
};
const session = {
  streamer: { slug: SLUG, name: "Tsukii" },
  realtime: { key: "abc123", cluster: "ap2", auth_endpoint: "/api/v1/realtime/pusher/auth", channels: CH },
};
const settings = {
  brand_color: "#ff0000",
  alert_box_scale: 1,
  alert_overlay_id: 1,
  leaderboard_overlay_id: 0,
  goal_overlay_id: 0,
  overlay_adjust_mode: false,
  leaderboard_widget_enabled: true,
  leaderboard_bg_enabled: true,
};
const goal = {
  active: true,
  name: "New mic &amp; stand",
  target_amount_inr: 1000,
  progress_inr: 250,
  brand_color: "#00ff00",
  goal_overlay_id: 0,
};

type Call = { url: string; init: RequestInit };
const fetches: Call[] = [];
let answers: Record<string, () => Response>;
const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });

class FakeSocket {
  static all: FakeSocket[] = [];
  sent: { event: string; data: { channel?: string; auth?: string } }[] = [];
  onmessage: ((m: { data: string }) => void) | null = null;
  onclose: (() => void) | null = null;
  constructor(public url: string) {
    FakeSocket.all.push(this);
  }
  send(text: string) {
    this.sent.push(JSON.parse(text));
  }
  close() {
    this.onclose?.();
  }
  receive(event: string, data: unknown, channel?: string) {
    this.onmessage?.({ data: JSON.stringify({ event, channel, data: JSON.stringify(data) }) });
  }
}
const flush = () => act(() => new Promise((r) => setTimeout(r, 0)));
const path = (c: Call) => new URL(c.url).pathname;
const paths = () => fetches.map(path);

beforeEach(() => {
  fetches.length = 0;
  FakeSocket.all = [];
  forgetToken();
  sessionStorage.clear();
  localStorage.clear();
  window.history.replaceState(null, "", `/alerts#token=${TOKEN}`);
  answers = {
    "/api/v1/obs/session": () => json(session),
    "/api/v1/obs/overlay-config": () => json(settings),
    "/api/v1/obs/leaderboard": () =>
      json({ enabled: true, top_donor: { name: "Ravi", total_amount_inr: 1500 } }),
    [`/api/v1/public/streamers/${SLUG}/goal`]: () => json(goal),
    "/api/v1/realtime/pusher/auth": () => json({ auth: "abc123:sig" }),
  };
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    fetches.push({ url, init });
    const answer = answers[new URL(url).pathname];
    return answer ? answer() : json({ error: "Not found" }, 404);
  });
  vi.stubGlobal("WebSocket", FakeSocket);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

/** Connect and subscribe every channel the view asked for. */
async function live() {
  await flush();
  await flush();
  const ws = FakeSocket.all[0]!;
  ws.receive("pusher:connection_established", { socket_id: "123.456" });
  await flush();
  await flush();
  for (const s of ws.sent) ws.receive("pusher_internal:subscription_succeeded", {}, s.data.channel);
  await flush();
  return ws;
}

describe("the OBS token", () => {
  it("is read from the fragment once, leaves the address bar, and is never taken from the query", () => {
    expect(takeToken()).toBe(TOKEN);
    expect(window.location.hash).toBe("");
    expect(window.location.href).not.toContain(TOKEN);
    expect(takeToken()).toBe(TOKEN); // a second effect run still has it, in memory
    forgetToken();
    window.history.replaceState(null, "", `/alerts#token=${TOKEN}`);
    vi.stubGlobal("obsstudio", { pluginVersion: "2.24.0" }); // inside OBS: a refresh reloads the current URL
    expect(takeToken()).toBe(TOKEN);
    expect(window.location.hash).toBe(`#token=${TOKEN}`); // kept, so a refresh still works
    expect(sessionStorage.length + localStorage.length).toBe(0);
    vi.unstubAllGlobals();
    forgetToken();
    window.history.replaceState(null, "", `/alerts?token=${TOKEN}`);
    expect(takeToken()).toBeNull();
    forgetToken();
    window.history.replaceState(null, "", "/alerts#token=short");
    expect(takeToken()).toBeNull();
  });
});

describe("alerts overlay", () => {
  it("sends the token only as a header, without cookies, and never in a URL, storage or the console", async () => {
    const logs = vi.spyOn(console, "log");
    const { AlertsOverlay } = await import("./alerts/alerts");
    render(<AlertsOverlay />);
    await live();
    expect(paths()).toContain("/api/v1/obs/session");
    for (const c of fetches) {
      expect(c.init.credentials).toBe("omit");
      expect(c.url).not.toContain(TOKEN);
      expect(new Headers(c.init.headers).get("x-obs-token")).toBe(TOKEN);
    }
    expect(FakeSocket.all[0]!.url).not.toContain(TOKEN);
    expect(sessionStorage.length + localStorage.length).toBe(0);
    expect(JSON.stringify(logs.mock.calls)).not.toContain(TOKEN);
  });

  it("subscribes to the token's own channels and reads its settings again after each subscription", async () => {
    const { AlertsOverlay } = await import("./alerts/alerts");
    render(<AlertsOverlay />);
    const ws = await live();
    expect(ws.sent.map((s) => s.data.channel)).toEqual([CH.alerts, CH.settings]);
    expect(ws.sent.every((s) => s.data.auth === "abc123:sig")).toBe(true);
    const reads = paths().filter((p) => p === "/api/v1/obs/overlay-config").length;
    ws.receive("pusher_internal:subscription_succeeded", {}, CH.settings); // a reconnect
    await flush();
    expect(paths().filter((p) => p === "/api/v1/obs/overlay-config").length).toBe(reads + 1);
  });

  it("shows what plays now as plain text, once per event, and hides it after a while", async () => {
    const { AlertsOverlay, SHOW_MS } = await import("./alerts/alerts");
    render(<AlertsOverlay />);
    const ws = await live();
    vi.useFakeTimers();
    const donation = {
      id: "d1",
      name: "Asha",
      amount: 150,
      currency: "INR",
      message: "Hi &lt;3 &amp; bye",
      kind: "tts",
    };
    act(() => ws.receive("audio-now-playing", { event_id: "e1", v: 1, donation }, CH.alerts));
    expect(screen.getByText(/Asha sent/)).toBeTruthy();
    expect(screen.getByText("Hi <3 & bye")).toBeTruthy();
    act(() =>
      ws.receive(
        "audio-now-playing",
        { event_id: "e1", v: 1, donation: { ...donation, name: "Twice" } },
        CH.alerts,
      ),
    );
    expect(screen.queryByText(/Twice/)).toBeNull(); // the same event again is dropped
    act(() => vi.advanceTimersByTime(SHOW_MS));
    expect(screen.queryByText(/Asha sent/)).toBeNull();
    act(() => ws.receive("audio-now-playing", { event_id: "e2", v: 1, truncated: true }, CH.alerts));
    expect(screen.queryByText(/ sent /)).toBeNull(); // a truncated payload shows nothing
  });

  const stored = "https://media.example/donation-media/tsukii_1_x.png"; // private: never loaded
  it.each([
    ["the new answer", { has_media: true }],
    ["an API that still sends the stored address", { media_url: stored }],
  ])("shows the text at once and adds the donor picture when the API signs it: %s", async (_, says) => {
    const signedPicture =
      "https://acct.r2.cloudflarestorage.com/bucket/donation-media/x.png?X-Amz-Signature=s";
    answers["/api/v1/obs/donations/d1/picture"] = () => json({ media_url: signedPicture, expires_in: 120 });
    const { AlertsOverlay } = await import("./alerts/alerts");
    render(<AlertsOverlay />);
    const ws = await live();
    const donation = {
      id: "d1",
      name: "Asha",
      amount: 150,
      currency: "INR",
      message: null,
      kind: "tts",
      ...says,
    };
    act(() => ws.receive("audio-now-playing", { event_id: "p1", v: 1, donation }, CH.alerts));
    expect(screen.getByText(/Asha sent/)).toBeTruthy(); // the text does not wait for the picture
    await flush();
    expect(document.querySelector("img")!.getAttribute("src")).toBe(signedPicture);
    expect(document.body.innerHTML).not.toContain(stored);
    const ask = fetches.find((c) => path(c) === "/api/v1/obs/donations/d1/picture")!;
    expect(ask.init.method).toBe("POST");
    expect(ask.init.credentials).toBe("omit");
    expect(new Headers(ask.init.headers).get("x-obs-token")).toBe(TOKEN);
    expect(ask.url).not.toContain(TOKEN);
  });

  const missed = (event_id: string, name: string) => ({
    event: "audio-now-playing",
    data: {
      event_id,
      v: 1,
      donation: { id: `d-${event_id}`, name, amount: 150, currency: "INR", message: null, kind: "tts" },
    },
  });

  it("shows an alert that started before it connected, once: not for the late live copy, a reconnect or a reload", async () => {
    answers["/api/v1/obs/alerts/current"] = () => json({ alert: missed("m1", "Early") });
    const { AlertsOverlay, SHOW_MS } = await import("./alerts/alerts");
    render(<AlertsOverlay />);
    const ws = await live();
    expect(screen.getByText(/Early sent/)).toBeTruthy();
    const ask = fetches.find((c) => path(c) === "/api/v1/obs/alerts/current")!;
    expect(new Headers(ask.init.headers).get("x-obs-token")).toBe(TOKEN);
    vi.useFakeTimers();
    act(() => ws.receive("audio-now-playing", missed("m0", "Next").data, CH.alerts));
    act(() => vi.advanceTimersByTime(SHOW_MS));
    vi.useRealTimers();
    expect(screen.queryByText(/ sent /)).toBeNull();
    act(() => ws.receive("audio-now-playing", missed("m1", "Early").data, CH.alerts)); // the live copy, late
    ws.receive("pusher_internal:subscription_succeeded", {}, CH.alerts); // a reconnect reads it again
    await flush();
    expect(screen.queryByText(/ sent /)).toBeNull();
    expect(JSON.stringify({ ...sessionStorage, ...localStorage })).not.toContain(TOKEN);
  });

  it("does not repeat the last alert after OBS reloads the source, and shows a new one", async () => {
    answers["/api/v1/obs/alerts/current"] = () => json({ alert: missed("r1", "Seen") });
    const { AlertsOverlay } = await import("./alerts/alerts");
    const reload = () => {
      cleanup();
      forgetToken();
      FakeSocket.all = [];
      window.history.replaceState(null, "", `/alerts#token=${TOKEN}`);
      render(<AlertsOverlay />);
    };
    reload();
    await live();
    expect(screen.getByText(/Seen sent/)).toBeTruthy();
    reload();
    const ws = await live();
    expect(screen.queryByText(/ sent /)).toBeNull();
    act(() => ws.receive("audio-now-playing", missed("r1", "Seen").data, CH.alerts)); // its live copy, late
    expect(screen.queryByText(/ sent /)).toBeNull();
    answers["/api/v1/obs/alerts/current"] = () => json({ alert: missed("r2", "Newer") });
    reload();
    await live();
    expect(screen.getByText(/Newer sent/)).toBeTruthy();
  });

  it("keeps a live alert that arrives while the missed one is being read", async () => {
    const { AlertsOverlay } = await import("./alerts/alerts");
    render(<AlertsOverlay />);
    const ws = await live();
    let answer!: (r: Response) => void;
    vi.stubGlobal("fetch", (url: string) =>
      new URL(url).pathname === "/api/v1/obs/alerts/current"
        ? new Promise<Response>((r) => (answer = r))
        : Promise.resolve(json(settings)),
    );
    ws.receive("pusher_internal:subscription_succeeded", {}, CH.alerts);
    await flush();
    act(() => ws.receive("audio-now-playing", missed("n2", "Live").data, CH.alerts));
    answer(json({ alert: missed("n1", "Older") }));
    await flush();
    expect(screen.getByText(/Live sent/)).toBeTruthy();
    expect(screen.queryByText(/Older/)).toBeNull();
  });

  it("leaves a text-only alert when the picture is refused, and asks nothing for a donation without one", async () => {
    answers["/api/v1/obs/donations/d2/picture"] = () => json({ error: "Picture not found" }, 404);
    const { AlertsOverlay } = await import("./alerts/alerts");
    render(<AlertsOverlay />);
    const ws = await live();
    const base = { amount: 150, currency: "INR", message: null, kind: "tts" };
    act(() =>
      ws.receive(
        "audio-now-playing",
        { event_id: "p2", v: 1, donation: { ...base, id: "d2", name: "Ben", media_url: "x" } },
        CH.alerts,
      ),
    );
    await flush();
    expect(screen.getByText(/Ben sent/)).toBeTruthy();
    expect(document.querySelector("img")).toBeNull();
    act(() =>
      ws.receive(
        "audio-now-playing",
        { event_id: "p3", v: 1, donation: { ...base, id: "d3", name: "Cy", media_url: null } },
        CH.alerts,
      ),
    );
    await flush();
    act(() =>
      ws.receive(
        "audio-now-playing",
        { event_id: "p4", v: 1, donation: { ...base, id: "d4", name: "Di", has_media: false } },
        CH.alerts,
      ),
    );
    await flush();
    expect(screen.getByText(/Di sent/)).toBeTruthy();
    expect(paths().filter((p) => p.includes("/picture"))).toEqual(["/api/v1/obs/donations/d2/picture"]);
  });

  it("shows a positioning guide only while the creator asks for it", async () => {
    const { AlertsOverlay } = await import("./alerts/alerts");
    render(<AlertsOverlay />);
    const ws = await live();
    expect(screen.queryByText("Positioning guide")).toBeNull();
    act(() =>
      ws.receive(
        "settings-updated",
        { event_id: "s1", v: 1, ...settings, overlay_adjust_mode: true },
        CH.settings,
      ),
    );
    expect(screen.getByText("Positioning guide")).toBeTruthy();
    const { violations } = await axe.run(document.body, { rules: { region: { enabled: false } } });
    expect(violations).toEqual([]);
  });

  it("says the link does not work when the token is missing or refused, and shows nothing for other failures", async () => {
    const { AlertsOverlay } = await import("./alerts/alerts");
    window.history.replaceState(null, "", "/alerts");
    render(<AlertsOverlay />);
    expect(await screen.findByText(/This OBS link does not work/)).toBeTruthy();
    expect(fetches).toHaveLength(0);
    cleanup();
    forgetToken();
    window.history.replaceState(null, "", `/alerts#token=${TOKEN}`);
    answers["/api/v1/obs/session"] = () => json({ error: "Invalid or missing OBS token" }, 401);
    render(<AlertsOverlay />);
    expect(await screen.findByText(/This OBS link does not work/)).toBeTruthy();
    cleanup();
    forgetToken();
    window.history.replaceState(null, "", `/alerts#token=${TOKEN}`);
    answers["/api/v1/obs/session"] = () => json({ error: "Too many requests" }, 429);
    render(<AlertsOverlay />);
    await flush();
    expect(document.body.textContent).toBe("");
  });
});

describe("goal overlay", () => {
  it("reads the public goal without the token, subscribes to its public channel, and applies progress events", async () => {
    window.history.replaceState(null, "", `/goal#token=${TOKEN}`);
    const { GoalOverlay } = await import("./goal/goal");
    render(<GoalOverlay />);
    const ws = await live();
    expect(ws.sent).toEqual([{ event: "pusher:subscribe", data: { channel: `${SLUG}-goal` } }]);
    const read = fetches.find((c) => path(c).endsWith("/goal"))!;
    expect(new Headers(read.init.headers).get("x-obs-token")).toBeNull();
    expect(read.init.credentials).toBe("omit");
    expect(screen.getByText("New mic & stand")).toBeTruthy();
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("25");
    act(() =>
      ws.receive("goal-progress", { event_id: "g1", v: 1, ...goal, progress_inr: 500 }, `${SLUG}-goal`),
    );
    expect(screen.getByRole("progressbar").getAttribute("aria-valuenow")).toBe("50");
    act(() => ws.receive("goal-progress", { event_id: "g2", v: 1, ...goal, active: false }, `${SLUG}-goal`));
    expect(screen.queryByRole("progressbar")).toBeNull();
  });
});

describe("leaderboard overlay", () => {
  it("shows the top donor and reads the board again on leaderboard-updated", async () => {
    window.history.replaceState(null, "", `/leaderboard#token=${TOKEN}`);
    const { LeaderboardOverlay } = await import("./leaderboard/leaderboard");
    render(<LeaderboardOverlay />);
    const ws = await live();
    expect(ws.sent.map((s) => s.data.channel)).toEqual([CH.leaderboard, CH.settings]);
    expect(screen.getByText("Ravi")).toBeTruthy();
    answers["/api/v1/obs/leaderboard"] = () => json({ enabled: false, top_donor: null });
    act(() =>
      ws.receive(
        "leaderboard-updated",
        { event_id: "l1", v: 1, enabled: false, top_donor: null },
        CH.leaderboard,
      ),
    );
    await flush();
    expect(screen.queryByText("Ravi")).toBeNull();
  });
});
