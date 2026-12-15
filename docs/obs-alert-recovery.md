# OBS alert recovery (REQ-OBS-1)

**Problem (DEV, 2026-12-14).** The player claims an item as soon as it connects. The claim writes `audio-now-playing`,
which Pusher delivers only to overlays connected at that moment. An alerts overlay that connects a little later, or that
is reconnecting, never shows the alert.

**Decision.** The outbox row the claim already writes is the playback state; nothing new is stored and there is no
migration. An overlay asks for it each time it (re)subscribes.

`GET /api/v1/obs/alerts/current` (OBS token) → `{"alert": {"event", "data"} | null}`

- The token's creator's newest `audio-now-playing` or `vaani-celebration` event, if it is at most **30 seconds** old: the
  age at which the publisher already drops a late `audio-now-playing` (P10-D11). Only the newest one, never a backlog.
- `data` is that event rendered **now** by the publisher's renderer, with the same `event_id` (only a silent item's
  `audio_url` differs: the API's own `/obs/silence.mp3`; overlays do not use it). So a
  donation that has since been rejected or fully reversed gives `null`, and a hidden message is `null`. An older alert
  is never offered in its place.
- Same rules as the other overlay reads: a valid token whose scope allows the alerts channel, the overlay origin, 60 reads
  a minute per token, `no-store`. Nothing is signed here: the picture still comes only from
  `POST /obs/donations/{id}/picture`. It reads only: it claims nothing and never touches the audio queue.

**Overlay.** It subscribes first and reads second, so an alert cannot fall between the two. It drops a recovered alert when:

| Case | How it is dropped |
|---|---|
| already received live (or the live copy comes after it) | same `event_id` |
| a newer alert arrived while the read was under way | the read's answer is ignored |
| already shown before this page was reloaded | the last `event_id` shown, kept in this source's `sessionStorage` (a random id; never the token) |

**Audio.** Unchanged, and already independent of overlays: the player claims with no overlay connected and with realtime
off. A claim marks the item played in the same transaction, so a second player, a reconnect or a player restart never
plays it again. Tests now pin this.

**Known limits.**
- An overlay that connects more than 30 seconds after the audio started does not show that alert.
- Two alerts overlays open at once each show the alert once, as they do for live events.
- A source that OBS destroys and creates again ("Shutdown source when not visible") within the 30 seconds is a new page
  with empty storage, so it shows the alert once more. Telling it apart from a first connection would need state per source.
- An alert hidden, rejected or reversed after it is on screen is not taken down early (as today).
