# Media backup (E7): what is built, and the design of the rest

Status: **partly built, nothing enabled.** Owner decisions MB-1..MB-7 (2026-12-05) approved the backup before V2
production launch; no bucket, token, unit, setting or server change exists or is made by this code. The economics gate
(below) is open, and the run itself needs a new go.

## Built (decision-free)

`backend/app/backup/media.py`, tests in `backend/tests/backup/test_media_status.py`:

| Piece | What it guarantees |
|---|---|
| `build_manifest(set, required, found)` | The media manifest of one database set: same name as the set, the set's dump SHA-256 and Alembic version, each required key with why it is required (the column or "library"), each found object's SHA-256, size and metadata, and every required key not found as `missing`. Keys are checked (no `..`, no leading `/`, no query); a found key that was not required is refused. |
| `write_status(state_dir, manifest)` | A plaintext `status.json` in the media state directory (`/var/lib/hyperchat-media-backup/<env>`, private 0700, refused otherwise): set, dump hash, required / present / missing counts, up to 200 missing keys, `complete`. No media bytes, no URL hosts. |
| `python -m app.backup.media status --env dev\|prod` | Exit **0** only when the status names the **newest complete local database set** and its dump hash, and nothing required is missing; **3** while anything is missing (every run, not only when newly missing); **2** with no status, an unreadable one, or one written for another set or dump. One JSON line on stdout. |

Rules this enforces (MB requirements 1 and 2): an incomplete set is never called restorable; a status describes exactly
one database snapshot; the offsite `COMPLETE.json` marker means "upload finished", never "restorable". DEV stays
incomplete until the platform library files are supplied (MB-7).

## Not built: the nightly run

Order of work once the economics gate and a go are given:

1. **Reference reader** from the dump file (`pg_restore --data-only -t donations -t streamers -t platform_soundboard_slots
   -t streamer_soundboard_slots -t creator_image_uploads -f -`), never the live database; first a test that parses real
   output including the `variants` jsonb.
2. **Selection** (the media column inventory of the 12-04 plan): paid donations only (`payment_status = 'success'`), all soundboard
   rows, `ready` creator images, the full `hypersounds/` and `hypersound-thumbs/` listing. Output: `required`.
3. **Fetch** with an Object Read only source token into root-only staging; output: `found`.
4. `build_manifest` + `write_status` (built), then the upload through `offsite.upload` with a media config (separate
   bucket, token, signing key and state directory; MB-5), and an alert unit that runs `media status` after the timer.
   A media failure never stops or fails the database backup (MB requirement 4).

### Full nightly or incremental

| | Full nightly (PLAN-v2) | Incremental (new or due objects only) |
|---|---|---|
| Stored | about 90 x one set | about (90 + R) / R x one set (R = re-copy interval; R = 14: about 7.4 x) |
| Nightly traffic | the whole set, down and up | new objects + about 1/R of the set |
| Lock | every live file has a copy at most 1 day old, so about 34 days of lock left (MB-3 holds) | newest copy has about 35 - R days of lock left (R = 14: about 21) |
| Retention / erasure | 90 days (MB-3, MB-4 hold) | about 90 + R days: **reopens MB-3 and MB-4** |
| Restore of set N | set N alone | set N's manifest plus the earlier sets it points to |
| Code | smallest; reuses `offsite` unchanged | a manifest that points to earlier sets, a "due" rule, a restore that gathers objects |

Recommendation: decide from the economics assessment (owner working notes, outside the repository). Full nightly while one set
stays under about 1-2 GiB and the owner's volume forecast keeps it there for a year; otherwise incremental with R = 14
and the MB-3 / MB-4 amendments put to the owner first. Do not build full nightly as a stopgap.

### Payments that succeed after a restore (MB-2)

A set holds paid media only. A donation pending at dump time can turn `success` after the database is restored (late
webhook, reconciliation) while the set lacks its file. Planned `media restore --late-payments`:

1. After restoring database set N and media set N, before reopening: list rows with `payment_status = 'pending'` that
   name a voice, media or TTS key.
2. For each key: if the media bucket survived and holds it, nothing to do; else look in later media sets; else record it
   as **unrecoverable**, and the restore is not reported restorable (the status rule above).
3. Re-run after payment reconciliation: rows now `success` with a missing file join the list.
4. Keep cleanup from deleting files named by listed rows until the list is closed.

Open (owner): whether the creator or donor is told or refunded for an unrecoverable file. Not checked: what OBS playback
and moderation do with a missing file.

### Restore drill (backup session; needs a scratch bucket go)

Quarterly, and once before launch: fetch media set N and database set N, decrypt offline, restore the media into a
scratch bucket, compare every object's SHA-256 and metadata with the manifest, restore the database set of the same name,
and check that every reference it contains is in the manifest or listed missing. The scratch-bucket checks of PLAN-v2
section 8 (token delete rights, lifecycle age from upload, lock refusal) run first.

## Proposal (not code): custom-audio takedown tool

Phase B decision B-3 assumes a way to take down one creator's custom sound; none exists (the 12-06 audit lists it as
conditional on a decision). Scoped proposal for an owner decision:

- **Action:** an administrator (with step-up) takes down one `streamer_soundboard_slots` row, with a reason. The slot is
  hidden, refused by checkout (`#262` filter) and by OBS playback (`app.soundboard.playback`), and an append-only
  audit row records who, when and why. The creator sees "removed by HyperChat".
- **The file is not deleted at once:** a paid donation may name it (custom sound sales, #267). Deletion happens when no
  paid donation within the retention period names it, or on a legal order (owner action). The backup then drops it from
  later sets and existing copies expire with their sets (about 90 days, MB-4).
- **Size:** one migration (takedown columns and guard, append-only audit table), one admin route, two read-path filters,
  tests: about 6-10 hours.
- **Owner decisions needed:** who may take down (admins only?); creator notice and appeal; refunds for donations that
  bought the sound; whether a takedown also blocks re-upload of the same bytes (hash list).
