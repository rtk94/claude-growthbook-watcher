# 0005. Attributing settings changes made through Claude Code's prompts

Date: 2026-12-10 · Status: accepted · Builds on [0001](0001-stack.md), [0002](0002-flattening-and-tracked-keys.md) · Issue #21

## Context

Settings attribution recognises one cause: a `/model` or `/effort` entry in a session transcript
within 15 s of the write. Claude Code also changes settings when the user accepts one of its own
prompts, and that leaves no transcript record.

The observed case, on 2026-12-10 (UTC):

| Time | What |
|---|---|
| 19:45:54 | a CLI session starts (its `SessionStart` hook attachments) |
| 19:47:13 | `settings.json` write: `modelSettings.<model>.autoCompactWindow` `"auto"` → `1000000` for all 9 models, logged `unknown` |
| 19:47:46 | the session's first prompt |

The user confirmed they made the change by accepting a prompt offering to change the auto-compact
window. Nothing in the transcript records it, so no window width would have matched it.

Claude Code does keep track of the prompt itself, in top-level keys of `~/.claude.json` (checked
read-only):

| Key | Now | Reading |
|---|---|---|
| `lowerAutoWindowTriedOn`, `lowerAutoWindowAskedOf`, `lowerAutoWindowToldTo` | 2 UUIDs, the same two | accounts the prompt reached |
| `lowerAutoWindowAnsweredBy` | 1 UUID | accounts that accepted |
| `autoCompactWindowsBeforeAuto` | 10 models → ints | earlier windows, presumably kept for undo |

The UUIDs are account ids, not session ids: one equals `oauthAccount.accountUuid` and none names a
transcript. Two accounts were in use that day, which fits.

**Unverified:** that `lowerAutoWindowAnsweredBy` grows in the same moment as the settings write,
and which of the two files is written first. cgw has never tracked these keys, so there is no
history to check, and this account has already answered.

## Decision

Three layers, tried in this order for each settings key, after a matching `/model` or `/effort`
command and before `unknown`:

1. **Prompt markers (direct evidence).** A third source, `prompts`, reads the same
   `~/.claude.json` and tracks each marker list in a fixed table as its **length only**
   (`prompt.lowerAutoWindowAnsweredBy` = 1). Account ids are never stored. Each table entry names
   the settings keys it explains: `lowerAutoWindowAnsweredBy` explains `autoCompactWindow` and
   `modelSettings.*.autoCompactWindow`. A change to one of those keys is attributed `prompt` when
   that marker grew within 15 s either side, either as a stored `prompts` event in the window or
   as a count in the current file higher than the stored one, since the two files race the same
   way transcripts do. Detail: `accepted the auto-compact window prompt
   (lowerAutoWindowAnsweredBy 0 → 1 at <ts>, +0.4s)`. The `prompts` source's own events are
   attributed `prompt` too (shown, or answered), with no fetch-time logic. The other marker
   lists (`TriedOn`, `AskedOf`, `ToldTo`) are tracked for context: one that grows with no answer
   is a prompt shown and declined.
2. **Session-start window (inference, for prompts not in the table).** A settings change made
   while a session was starting is attributed `session_start`: some session's first user prompt
   (a real prompt, not a meta or injected record, see ADR 0003)
   comes after the write and within 5 minutes of it, and that session had no user prompt before
   the write. The detail says it is inferred: `inferred: made 33s before the first prompt of
   session <id>, likely a startup prompt`. It is per pass, not per key, and never overrides a
   command or a prompt marker.
3. **`unknown`** when neither holds, as now.

Changes per key use the existing `overrides` path in `Store.commit`, as `client_switch` does. The
event that motivated this (19:47:13) keeps its `unknown`: the markers it would need were never
recorded.

## Alternatives considered

- **Shape of the change** (the same key changed identically under every `modelSettings` entry in
  one write): a hand edit with search-and-replace looks the same, and with layer 1 in place it
  adds nothing for the known prompt. Not used, not even as detail.
- **Widen the transcript window:** there is no transcript entry to find, at any width.
- **Track the marker lists as values:** stores account ids in the database and in every backup.
  The length answers the question.
- **Put the markers on the `flags` source** (a `prompt.` prefix, like `unpin.`): flag passes are
  attributed by fetch time, so a marker change would be `unknown, flag cache changed without a
  new fetch time` unless every flag code path learned an exception. A source of its own keeps
  flag attribution untouched, at the cost of reading the 300 KB file twice per pass (~4 ms each).
- **Match every unknown marker-like key by pattern** (`*AnsweredBy`, `*AskedOf`): one prompt is
  known; guessing the naming of future ones would attribute changes on a pattern nobody has seen
  work. New prompts are added to the table when observed, and layer 2 covers them until then.
- **Rewrite the attribution of an event already stored** when its marker arrives late: the event
  log is append-only, and the file race is handled at match time instead.

## Consequences

- New attribution kinds `prompt` and `session_start`; README's table and `cgw report` docs gain
  them. A tracked-key addition to ADR 0002's list, so the flattening rules there apply.
- The known prompt is matched by evidence, and unknown prompts get a labelled guess rather than
  nothing. A hand edit followed within 5 minutes by a new session's first prompt is mislabelled
  `session_start`: the detail says "inferred" so a reader can discount it.
- Layer 2 needs transcript reads by first-prompt time, which the existing tail reader does not
  give for a long file. A starting session's file is small, so reading new or recently created
  files from the head is enough; a resumed session appending to an old file is not covered.
- Live verification of layer 1 waits until the prompt appears again (another account, or a reset).
  Until then it is proven only against fixtures built from the shapes above.
- Revisit if the markers turn out not to grow with the write (layer 1 then never fires), if
  Claude Code starts writing prompt answers to transcripts, or if `session_start` mislabels show
  up in practice: narrow the window or drop the layer.

## Amendment (2026-12-10, during the build)

- **Layer 1 is built without the "count in the current file" check.** `prompts` is collected
  before `settings` in every pass, so an answer written in the same burst is already a stored
  event when the settings change is attributed. The file check would only repeat that. An answer
  that lands in a later burst than the settings change is missed and stays `unknown`.
- **No prompt matching in the startup pass.** Everything that pass finds gets the same timestamp,
  so a 15 s window would match an answer and an edit made days apart while the service was down.
  Such changes stay `startup_gap`; the marker's own event still records the answer.
- **A marker that is not a list is stored as `null`**, not an error: raising skipped the whole
  source on every write, and the other markers with it.
- **Layer 2 is built as a later refinement** (decided with Rich, 2026-12-10). Transcript files are
  created at the session's first prompt: across 40 recent files, creation time was within 1 s of
  the first prompt, and startup records are written then with their earlier timestamps. In the
  observed case the file did not exist until 19:47:46. So a settings pass that ends `unknown` is
  held in memory for `REFINE_FOR` (5 min 30 s), and the watch loop rechecks it every 10 s. It is
  refined to `prompt` if a matching answer has been stored since, else to `session_start` when
  both hold: a Claude Code process of this user started in the 10 min before the change (read
  from `/proc/<pid>/stat` when the change is recorded, readable inside the service sandbox), and a
  transcript written since has its first prompt (or slash command) within 5 min after it. The
  launch condition was added after review: without it, "edit a setting, then launch `claude`",
  the commonest innocent shape, matched. Transcript records before the first prompt are not
  required, since 129 of 329 transcripts checked had none.
- **This reverses "the event log is append-only"** for one case: `Store.refine_events` updates
  `attribution` and `detail` of events that are still `unknown`, and nothing else. A found cause is
  never replaced, so a second refinement is a no-op. Held passes live in memory only: a restart
  gives up on them and they stay `unknown`. `startup_gap` events are never refined.
- Replayed on the real data: the 19:47:13 change resolves to `session_start` ("a Claude Code
  process started 80s before the change, and session … showed its first prompt 33s after it").
  A control time resolves to nothing, and so does an edit 10 s before Claude Desktop launched at
  21:22:50, which matched before the launch condition. The transcript scan took 2 ms.
- A refinement that fails (a locked database, say) is logged, and the change still expires.
