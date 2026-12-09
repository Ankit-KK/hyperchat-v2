/**
 * A minimal Pusher client (protocol 7): connect, subscribe to a few channels (private ones authorized through the
 * API, public ones as they are), answer pings, and hand each channel's events to the caller. Every successful
 * subscription is reported, so the caller re-reads from the API after a first connect and after every reconnect: what
 * happened while not subscribed is never assumed. A dropped or refused connection is retried, at most once a minute.
 * Used by the dashboard (one private channel, session auth) and the OBS overlay (token auth, plus the public goal).
 * shortcut: no presence channels, no client events, no buffering; add pusher-js if a view ever needs those.
 */
export type LiveState = "off" | "connecting" | "live";
export type LiveChannel = {
  name: string;
  /** The signed `auth` string for a private channel (null: refused); absent for a public channel. */
  authorize?: (socketId: string) => Promise<string | null>;
};
export type LiveSetup = { key: string; cluster: string; channels: LiveChannel[] };

const RETRY_MS = [5_000, 10_000, 30_000, 60_000];

export function connectPusher({
  setup,
  onEvent,
  onSubscribed,
  onState,
  client,
  Socket = WebSocket,
}: {
  /** Key, cluster and channels; null when realtime is off or the read failed (tried again later). */
  setup: () => Promise<LiveSetup | null>;
  onEvent: (channel: string, event: string, data: unknown) => void;
  onSubscribed: (channel: string) => void;
  onState: (state: LiveState) => void;
  client: string;
  Socket?: typeof WebSocket;
}): () => void {
  let stopped = false;
  let socket: WebSocket | null = null;
  let retry: ReturnType<typeof setTimeout> | undefined;
  let attempts = 0;

  /** Off for now, and another try later: a dropped network must not end live updates. */
  function later() {
    onState("off");
    if (stopped) return;
    retry = setTimeout(() => void open(), RETRY_MS[Math.min(attempts++, RETRY_MS.length - 1)]);
  }

  async function open() {
    if (stopped) return;
    onState("connecting");
    const config = await setup();
    if (stopped) return;
    if (!config || !config.channels.length) return later();
    if (!/^[A-Za-z0-9]+$/.test(config.key) || !/^[a-z0-9-]+$/.test(config.cluster)) return later();
    const ws = new Socket(
      `wss://ws-${config.cluster}.pusher.com/app/${config.key}?protocol=7&client=${client}&version=1.0&flash=false`,
    );
    socket = ws;
    ws.onmessage = (message) => void handle(ws, config.channels, String(message.data));
    ws.onclose = () => {
      if (socket !== ws) return;
      socket = null;
      later();
    };
  }

  async function handle(ws: WebSocket, channels: LiveChannel[], raw: string) {
    let msg: { event?: string; channel?: string; data?: unknown };
    try {
      msg = JSON.parse(raw);
    } catch {
      return;
    }
    const data = typeof msg.data === "string" ? safeParse(msg.data) : msg.data;
    const mine = channels.some((c) => c.name === msg.channel);
    if (msg.event === "pusher:connection_established") {
      const socketId = (data as { socket_id?: unknown })?.socket_id;
      if (typeof socketId !== "string") return ws.close();
      for (const channel of channels) {
        const auth = channel.authorize ? await channel.authorize(socketId) : undefined;
        if (stopped || socket !== ws) return;
        if (auth === null) return ws.close(); // a refused channel: off, and tried again later
        ws.send(JSON.stringify({ event: "pusher:subscribe", data: { channel: channel.name, auth } }));
      }
    } else if (msg.event === "pusher_internal:subscription_succeeded" && mine) {
      attempts = 0;
      onState("live");
      onSubscribed(msg.channel!);
    } else if (msg.event === "pusher:ping") {
      ws.send(JSON.stringify({ event: "pusher:pong", data: {} }));
    } else if (mine && msg.event && !msg.event.startsWith("pusher")) {
      onEvent(msg.channel!, msg.event, data);
    }
  }

  void open();
  return () => {
    stopped = true;
    clearTimeout(retry);
    socket?.close();
    socket = null;
  };
}

function safeParse(text: string): unknown {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}
