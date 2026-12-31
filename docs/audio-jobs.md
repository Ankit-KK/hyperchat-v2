# Background jobs and donation audio (Phase 8)

Replaces the legacy Edge Functions `generate-donation-tts`, `generate-donation-music`, `generate-donation-sfx`
and `transcribe-voice-sarvam` (and the fire-and-forget calls to them from the payment and moderation paths)
with a durable PostgreSQL job queue and a worker process. Pusher, the OBS audio queue and the bots are later
phases: they read the state Phase 8 writes (`donations.tts_audio_url`). Phase 9: the job's completion also
writes the realtime `audio-ready` event in the same transaction ([`realtime.md`](realtime.md)).

```
approval transaction (Phase 7 auto-approve / Phase 5 dashboard approve)
   └─ INSERT jobs(kind=donation_audio, dedupe_key=<donation id>)         same transaction
worker (python -m app.worker, hyperchat-worker.service, N slots)
   └─ claim: UPDATE … (SELECT … FOR UPDATE SKIP LOCKED LIMIT 1) + 3-minute lease
       └─ handler → R2 (this environment's bucket) → finish job + donation update   same transaction
```

## Jobs (`public.jobs`, migration 0011)
- **Columns:** `kind`, `dedupe_key`, `payload` (ids only: `{"donation_id": "<uuid>"}`), `status`, `attempts` / `max_attempts`, `available_at`, `locked_by` / `locked_until` (the lease), `started_at`, `completed_at`, `last_error` (a reason code, never a provider body), `result`, timestamps.
- **Statuses:** `queued` → `running` → `succeeded` | `failed`.
  - A partial unique index on (`kind`, `dedupe_key`) over queued/running jobs makes enqueueing idempotent; a new job is possible once the previous one finished.
  - A retry goes back to `queued` with a later `available_at`.
- **Claiming:** `FOR UPDATE SKIP LOCKED`, so concurrent workers never take the same job and never wait on each other.
  - A running job whose lease expired (crash, kill -9, lost connection) is claimed again by any worker. That counts as an attempt, and `last_error = lease_expired`.
- **Fencing:** every later write (finish, retry, release) requires `locked_by = <this worker>` and `status = running`. A worker that lost its lease can never complete, retry or release the job; its transaction (including the donation update) rolls back.
- **Graceful stop (SIGTERM):** the worker stops claiming and gives running jobs 50 s (systemd `TimeoutStopSec=60`). Jobs still running are then released without counting the interrupted attempt.
- **Retention:** the daily cleanup (`python -m app.cli cleanup`) deletes jobs finished more than 30 days ago and `tts_moderation_audit` rows older than 90 days (legacy retention).
- **Manual enqueue:** `python -m app.cli --env-file /etc/hyperchat/api.env enqueue-donation-audio <donation id>`. Historical donations are never enqueued automatically.

| kind | max attempts | backoff |
|---|---|---|
| `donation_audio` | 4 | 5 s × 2ⁿ⁻¹, ±20 % jitter, ≤ 60 s; `Retry-After` honoured (≤ 60 s) |
| `transcription` | 3 | 30 s × 2ⁿ⁻¹, ±20 % jitter, ≤ 300 s (after the paid call only a 429 is retried, see below) |

**Retryable:** timeout, network, HTTP 429, 5xx, malformed provider response (incl. non-MP3 audio), R2 failure, database failure (the lease expires and the job is claimed again), unexpected errors.
**Permanent:** HTTP 401/403 (credentials), 402 (quota), other 4xx (rejected, `bad_prompt`), a moderation block, invalid voice id, audio over 5 MB or 60 s, an invalid or missing voice object.
A permanent failure or the last failed attempt fails the job and runs the kind's fallback in the same transaction: for donation audio, the silence URL.

## Donation audio (`donation_audio`)
The donation is re-read when the job runs. If it is gone, unpaid, no longer approved, fully refunded or reversed (`app.payments.figures.FULLY_REVERSED`, REQ-P1), or already has `tts_audio_url`, the job finishes as `skipped`. Nothing queues it again by itself if the reversal is later undone (a dispute won): use the manual enqueue above, then replay it (the queue takes nothing older than 24 hours). Otherwise, in the legacy order:

1. **hypersound**: nothing to generate.
2. **voice message**: nothing to generate. The URL must be this creator's Phase 6 upload key in this environment's bucket, and the object must exist.
3. **AI sound effect** (migration 0047; `ai_kind = 'sfx'`): ElevenLabs sound-generation of the donor's `ai_prompt`, `duration_seconds` = the creator's length snapshotted at checkout (`ai_seconds`, 3-10 s), `model_id` `eleven_text_to_sound_v3`, `prompt_influence` 0.3.
4. **AI music** (`ai_kind = 'music'`): ElevenLabs music, `model_id` `music_v2_5`, `music_length_ms` = `ai_seconds` × 1000 (5-30 s).
   - **Inside the HyperSound option:** always auto-approved, played even with the creator's TTS off. The prompt is moderated before the paid call (`moderate_for_tts` on the donor name and the prompt, the per-donor probe limit, fail closed).
   - **A blocked prompt plays silence**: the donation stays paid, approved and credited, a `tts_moderation_audit` row is written, and the creator's dashboard shows the donation as blocked by moderation (`ai_blocked`, the prompt hidden). The donor is never told.
   - **Limits:** at most 10 sound effects and 5 music per donor per creator per hour, none while another of theirs is still queued. Checkout refuses past them with 409 before any order exists; this job checks again (two orders paid in a race), counting only the donor's requests made before this one: past the hourly limit it plays silence (`ai_rate_limited`); while an earlier one still waits for its audio it retries (`ai_in_flight`) instead, so the request made first always plays.
   - **ElevenLabs parameters:** `duration_seconds` "at least 0.5 and at most 30" (https://elevenlabs.io/docs/api-reference/text-to-sound-effects/convert); `music_length_ms` "between 3000ms and 600000ms" (https://elevenlabs.io/docs/api-reference/music/compose). `eleven_text_to_sound_v2`, the sound-generation default, is removed on 1 March 2027 (https://elevenlabs.io/docs/overview/capabilities/sound-effects), so v3 is pinned.
   - **The typed `!sfx <prompt>` / `!testmusic <prompt>` commands are retired** (owner 2026-11-29): a text donation's message is only spoken text.
5. **media**: TTS announcement "… And they sent a GIF / an image / a video." when the creator's TTS is on.
6. **text**: TTS when TTS is on and `amount_inr` ≥ max(₹40, the creator's TTS minimum).
7. **anything else** (TTS off, below the minimum): the silent fallback.

- **Storage:** generated audio goes to `tts-audio/<creator uuid>/<donation uuid>-<tag>.mp3`. The tag is the first 32 hex of
  HMAC-SHA256("tts-audio-key:" + TTS_MODERATION_HASH_KEY, "<creator uuid>:<donation uuid>"): deterministic, but an OBS
  token holder, who sees both ids, cannot name audio it is never handed (a hidden message is claimed as silence;
  security audit run-4). Without the key nothing is generated (moderation already fails closed).
- **Audio from before the keyed tag:** it sits at the derivable `tts-audio/<creator uuid>/<donation uuid>.mp3`. The
  public bucket serves anonymous GETs (run-4 NV4-6, DEV: 200), so remove it with
  `python -m app.cli --env-file <api.env> legacy-tts-audio`.
  - **Default (read-only):** count, bytes and referencing donations. No object is read.
  - **`--delete --confirm-database <db>` [APPROVAL]:** first points those donations at the silence object (a replay
    then plays silence, never a 404), then deletes exactly the pre-keyed objects.
  - **Never touched:** keyed names and anything else.
  - **Partial result:** the listing stops at 200 000 objects under `tts-audio/`. Past that the command prints
    `"complete": false` and `PARTIAL` and exits 1 (run-6 NV6-5): objects past the cap were not checked, so a
    `legacy` of 0 is not a clean result.
- **No double charge:** before any paid call, the handler looks for that object. A previous attempt that generated and stored it but never reached the database is reused, never paid for twice.
- **Write rule:** `tts_audio_url` is only set while it is NULL, the donation is still paid and approved, and it has no voice message or hypersound. It is never overwritten.
- **Silence:** `system/silence.mp3` is ~1 s of silent MPEG frames generated by the code and uploaded once by the worker. Nothing references the legacy bucket.

**TTS text:**
- A random hype line for the amount tier (7 tiers × 20 lines, vendored from legacy) with the donor name and spoken amount, then the message.
- The message is HTML-entity-decoded (checkout stores it escaped), sanitised (tags, zero-width/bidi and control characters), with character runs and repeated phrases capped.
- Emoji become spoken names: Hindi CLDR names (vendored, pinned: `cldr-annotations-full@45.0.0`) for the default Hindi accent, otherwise English names from Python's Unicode data. Nothing is fetched at runtime.
- Donor text cannot inject ElevenLabs audio tags.

**Speech routing** (legacy, plus D4):
- `tts_voice_id` `moss_audio_*` uses MiniMax `t2a_v2` / `speech-2.8-hd`. Emoji-spam messages (more than 5 unique emoji) go to ElevenLabs when `el_voice_id` is set.
- Any other voice uses ElevenLabs when `el_voice_id` is set: `eleven_v4` (owner 2026-11-28; it performs the square-bracket audio tags; voice settings stability 0.5 and similarity 0.75 only, as v4 has no style, speed or speaker-boost setting), falling back on any failure to `eleven_multilingual_v2` without audio tags (stability 0.5, similarity 0.75, style 0.3, speaker boost). When both fail, the fallback's error is reported. Endpoint `POST /v1/text-to-speech/{voice_id}`, `mp3_44100_128`.
- Otherwise MiniMax with `HYPERCHAT_MINIMAX_DEFAULT_VOICE_ID`.
- Provider audio must be a valid MP3 (Phase 6 parser), non-empty, at most 5 MB and 60 s.

## Moderation (at checkout, and before every paid call)
- **At checkout (owner 2026-11-30, option A):** before any Razorpay order or donation row exists, the filter runs on the donor name, the message (or AI prompt) and both together. A block is a 422 "This message can't be sent. Please change it and try again." It never says which word or field matched. The `payment_rejected` security event carries only `content_blocked` (or `content_check_failed` when the filter itself fails, also refused). The streamer name is a target for the context rules, never part of the analysed text there.
- **Engine:** `mod-2.0.0+dict-1.3.0`: the legacy deterministic engine (`mod-1.1.0+dict-1.2.0`), hardened after the 2026-11-29/30 security audit. When the legacy views allow a text, the donor's own text is checked again through the TR39 confusables skeleton (`app/audio/data/confusables_skeleton.json`, generated from Unicode 16.0.0 `confusables.txt` by `backend/scripts/gen_confusables.py`), `*`/digits/symbols inside a word as wildcards, a word split between name and message, and words written backwards or without vowels. Compounds are caught by `substring` (5+ letters) or `compound: edge` (4 letters) on every blocking term. Decisions match the legacy golden fixture except the reviewed changes in `tests/audio/fixtures/moderation_golden_delta.json`.
- **Extra word lists (T29; content waits for owner decision O1):** every `app/audio/data/moderation_lists/<name>.json` (`{LIST_VERSION, TERMS, PHRASES, ALLOWLIST}`, entries shaped like the vendored dictionary's) is added to the one compiled dictionary, in file-name order, so checkout and audio time both use it. A malformed file, an unknown key or a duplicate id fails at import (the API and worker refuse to start rather than block every donation); each loaded list is appended to `DICTIONARY_VERSION` as `+<name>-<version>`. None ship yet, so behaviour is unchanged. Tests: `tests/audio/test_moderation_lists.py`.
- **Fail closed:** a missing `HYPERCHAT_TTS_MODERATION_HASH_KEY` or any error means no provider call and silent audio.
- **Audit:** a block writes a `tts_moderation_audit` row with HMAC-SHA256 of `<creator id>:<normalised donor name>`, never the name or the text.
- **Probe limit:** 3 blocks for a supporter within an hour block everything they send until the hour has passed.

## Voice transcription (`transcription`, D1, migration 0116)
`GET|POST /api/v1/dashboard/streamers/{streamer}/donations/{donation_id}/transcription`
- **Access:** owner, linked account or admin. POST passes the Origin + CSRF check. Responses are `no-store`.
- **POST:**
  - **200** `{"status": "completed", "transcript": …}` when it exists.
  - **202** `{"status": "queued"|"running"}` after enqueueing (deduplicated).
  - **404** for an unknown donation or another creator's donation; **409** when there is no voice message.
  - **409** for a donation that was fully refunded or reversed (Q-69). One reversed after the request is skipped by the job. No provider is called in either case. A transcript made earlier stays readable, and a partly refunded donation can still be transcribed.
    - The job reads the donation again after fetching the voice file, directly before the paid call. A reversal applied by then means no call.
    - A reversal that arrives **during** the provider call cannot undo the call, so that one call is paid. Its transcript is not stored: storing locks the donation row and checks again, and it waits for a reversal that is being applied at that moment. The job then ends as `succeeded` with the outcome `not_stored`. The owner accepts that such a call can cost money.
    - A reversal applied after the transcript was stored leaves it readable.
    - "Fully reversed" means the same as for playback (REQ-P1): accounting has **applied** refunds or lost disputes for the whole captured amount. A refund that accounting has not applied (accounting off or frozen, a hold, an open dispute, an imported donation) does not count.
  - While a job is queued or running, a further request only returns its status, also when many arrive at once.
  - **409** when the voice message is **too old**: it arrived before the last restart of transcription (below). It can still be played, and an existing transcript stays readable.
  - **409** when the donation's 3 requests or 3 provider calls are **used up**.
  - **429** after 30 requests per creator per hour; **503** when transcription is unavailable or stopped.
- **GET:** `{"status": "none"|"queued"|"running"|"completed"|"failed", "transcript": …|null}`.
- **The job:**
  - Reads only that donation's own Phase 6 voice object: validated key, size-capped read (5 MB) from this environment's bucket. Never a URL from the request.
  - Sends it to Sarvam `POST /speech-to-text` (`saaras:v4`, mode `transcribe`: the text stays in the spoken language, which Sarvam detects). WebM and Opus are supported.
  - Sarvam takes at most **30 seconds** of audio per request. A creator's own tiers end at 30 seconds (the database checks it) and a payment accepts 0.1 seconds more; the built-in tiers end at 15. `platform_voice_tiers` has no such check: none of its rows may be above 30. What Sarvam does with the last tenth of a second is not documented; a refusal (400) fails the job without a retry. Before transcription is switched on, read that table and try a 30-second recording.
  - Read in Sarvam's public documentation on 2026-12-29, never called: prices are per second of audio, from 0.49 INR per minute without GST; 150 requests per minute on the smallest plan. No size limit is documented.
  - Stores the transcript once in `donation_transcripts`. It is never re-run per dashboard view.
- **Why a reversal and the write cannot miss each other:** every function that applies or undoes a reversal locks the donation row (`FOR UPDATE`). Storing first takes `FOR SHARE` on the same row, then inserts in a new statement that checks the reversal, in one `READ COMMITTED` transaction. So the reversal is either committed and seen, or it waits until the transcript is stored.
- **At most 3 requests and 3 provider calls per donation, for good** (owner decision 2026-12-15). The calls count over all requests and all automatic retries, so a 429 uses one of them.
  - The database counts them in `transcription_requests` and `transcription_calls` (ids, numbers, times and codes only). They are separate from the jobs, so no clean-up gives anything back.
  - The worker reserves a call and commits it **before** it contacts the provider. A crash, a timeout or an unclear answer never gives it back. No database connection is held during the call.
  - A refused or repeated request uses nothing.
- **Who may call and save:** only the claim that still owns the job: `running`, its `claim_no`, lease not over. The database adds 1 to `claim_no` on every claim. Finishing, retrying, deferring and releasing a job check `claim_no` too, for every job kind.
  - Reserving the call checks the ownership, the donation, the reversal and what is left, in one transaction. Then the remaining time is checked.
  - Saving locks the job row, checks the ownership again, locks the donation row, checks the reversal and inserts, in one transaction. Nobody can take the job over meanwhile. No other way to write a transcript exists for the runtime roles.
  - A worker that lost its job makes no call, saves nothing and does not touch the job. An answer it already had is lost.
- **Stopped and too old:** transcription works only after `transcription_restart()` (owner role) was run in this very database. Every donation that exists at that moment is too old for good (Q-88). A new installation and a restored database start stopped. Procedure: docs/backup-recovery.md, "Transcription after a restore".
- **Older releases:** their worker only knows the job kind `voice_transcription`, which nothing creates any more.
- **No automatic repeat of an unclear call:**

  | What happens | Result |
  |---|---|
  | Timeout, lost connection, 5xx, unreadable answer or an unexpected error | The job fails without a retry, because the provider may have charged |
  | 429 (rate limited) | Tried again after the backoff or the provider's `Retry-After`, while one of the donation's 3 calls is left. If `Retry-After` is longer than 300 seconds or not a number of seconds, the job fails. Sarvam does not document whether it charges for a 429 |
  | The answer arrived and saving fails | The save is tried 5 times in about 15 seconds. If the database stays away or the time is up, the answer is lost and the job fails without a new call |
  | The worker stops during the call or before the save (shutdown) | The job fails as `interrupted`. It is not put back in the queue |
  | The worker is killed, or its lease runs out | Before a call was reserved: the next worker runs the job again. After it: the next worker makes no call, and the job fails as `earlier_attempt_interrupted`, or is skipped when a transcript exists |
  | The connection is lost while a call is being reserved | No call. If the reservation was committed, it stays used |

- **Time limit:** download, call and all tries to save end before the job's lease (180 s) does, counted from the claim.
  - The call gets at most 60 seconds in all and starts at most 75 seconds after the claim. A worker that was frozen past that starts no call (`too_late_for_call`). The job is tried again, unless the call was already reserved: then it is used up and the job fails.
  - A machine that is suspended as a whole during the call is an exception, because its clock may stand still too. It still cannot save after losing the job.
- **What this does not promise:** billing exactly once is not possible here.
  - Our time limit ends our waiting. It does not prove that the provider stopped working or charging.
  - A refund during a started call can still cost money, and so can a call that gave no answer.
  - A second deliberate request can pay again. Sarvam documents no idempotency key and does not say which failed calls it charges.
  - **Most provider calls this release starts per donation: 3 in total.** The database limits the work it hands out. It cannot stop another program that holds the provider key.

## Configuration (`/etc/hyperchat/api.env`, names only)
`HYPERCHAT_AUDIO_PROVIDERS_ENABLED` (default `false`), `HYPERCHAT_MINIMAX_API_KEY`, `HYPERCHAT_ELEVENLABS_API_KEY`,
`HYPERCHAT_SARVAM_API_KEY`, `HYPERCHAT_TTS_MODERATION_HASH_KEY`, `HYPERCHAT_WORKER_CONCURRENCY` (default 2),
`HYPERCHAT_MINIMAX_DEFAULT_VOICE_ID`.
- **Providers are called only** when providers are enabled **and** the provider's key is set. Otherwise donation audio resolves to silence and transcription answers 503.
- **Database role:** the worker uses the API's database role (`hyperchat_app`, D6).

## Logging
Job ids, kinds, attempts, durations and reason codes only. Never provider keys, request or response bodies, donor names or messages, transcripts or voice audio.
