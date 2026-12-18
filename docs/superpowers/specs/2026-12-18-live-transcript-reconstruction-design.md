# Live Transcript Reconstruction Design

- Date: 2026-12-18
- Status: Proposed — awaiting approval
- Scope: mem-mcp live notes / live transcription pipeline

## Intent and why

ASR arrives in batches (typically 15–30 s chunks from asr-mcp/Whisper), so the stored `:TranscriptionSegment` rows are batch artifacts rather than natural speech units. Batch boundaries split sentences mid-thought, start capitalized fragments after lower-case clauses, and include spoken self-corrections. The current background mode uses those raw segment rows to update the running note continuously (`start_note_job(..., "unconsumed")`), which conflates two different jobs:

1. Reconstructing faithful continuous speech from ASR batches.
2. Summarising the meeting into the durable note.

The requested behavior is the reverse of the current background feature:

- **While recording:** a background pass reconstructs the ASR batch segments into a faithful, coherent speech transcript. It does **not** update the note.
- **When the recording is paused (including Stop, which ends in the paused state):** the note is updated incrementally in the background from the reconstructed speech since the previous pause. The note remains the existing durable `Fact` in category `Notes`.
- Raw ASR segments remain untouched in Neo4j as evidence and remain editable/deletable. The reconstructed transcript is a separate artifact/field.
- Spoken self-corrections and spoken editing instructions (for example "meet Tuesday… sorry, Wednesday", or "remove the last sentence") are reflected in the reconstructed speech, while the raw segment text stays verbatim.

## Goals

- Produce a separate reconstructed transcript per transcription that renders as coherent speech with speaker paragraphs and natural timestamps (not artificial ASR batch cuts).
- Run reconstruction continuously during recording when background mode is enabled; otherwise defer reconstruction until pause.
- Preserve all speech content faithfully: merge boundary artifacts, repair punctuation/capitalisation, and honor spoken self-corrections/editing instructions; do not summarize, invent, or drop content.
- Automatically run an incremental note update in the background when recording pauses, using reconstructed speech since the last note-covered revision.
- Render reconstructed speech as the primary Transcription pane content; keep raw ASR batch segments in a collapsible secondary section with existing edit/delete controls.
- Keep all background work serialized and observable over SSE; no `/status` polling.
- Preserve existing note generation semantics (prompt/tools/references/KV history), raw segment evidence, sharing/auth, and savepoint behavior.

## Non-goals

- Do not rewrite raw `:TranscriptionSegment` rows in place.
- Do not run note updates while recording (neither automatic nor manual Update now/Rebuild).
- Do not reconstruct audio or change asr-mcp transcriber behavior.
- Do not change the existing note `Fact` model, reference rules, or note prompt/tool contract beyond feeding it reconstructed blocks instead of raw batch text.
- Do not introduce `/status` polling or move live state out of SSE.
- Do not require background mode for pause-time reconstruction + note update; background mode only decides whether reconstruction also runs while the microphone is open.

## Constraints and hard rules

- Python code runs on Python 3.11+; `asyncio.CancelledError` is a `BaseException` and must not be swallowed accidentally. Cleanup/status/gate release must still run on every exit.
- `MEM_LIVE_BACKGROUND_SUMMARIZE=0` is the audio-first default: no LLM/embedding work may run while the recording socket is open. With `1`, background LLM work is allowed alongside recording (same VRAM tradeoff as today).
- Keep `MEM_LIVE_BACKGROUND_SUMMARIZE` and the existing `backgroundSummarize` API field names for configuration compatibility; document that the flag now gates continuous **transcript reconstruction** while recording, not continuous note updates.
- `LivePriorityGate` / recording gate and pause/stop tail-flush rules remain intact: stop/pause waits for ASR tail storage and queue drain, then releases the gate and emits `live_gate_released`.
- Reuse existing LLM reliability/timeouts/logging and one active LLM work slot per transcription/user so transcript and note jobs cannot race each other or corrupt the transcript JSON.
- Neo4j is the only source of truth for raw segments, reconstructed blocks, and the note relationship; savepoints already include the graph.
- Keep the dependency-light focused test discipline from `AGENTS.md` and `docs/focused-tests.md`; tests must not import DB drivers or require Neo4j/Qdrant/Ollama.

## Approaches considered

### Chosen: dedicated reconstruction pipeline with structured blocks

Store reconstructed speech as ordered blocks mapped to raw ASR source segments, with a running rendered text snapshot. A separate transcript background job reconstructs dirty/unreconstructed raw segments; a pause-triggered pipeline runs pending reconstruction then the existing incremental note job over newly reconstructed blocks. `live_transcript_updated` / `live_transcript_job` SSE events drive the pane.

Trade-off: adds new persistence fields, jobs, events and UI, but gives exact source mapping, safe incremental note inputs, revision tracking for spoken corrections/edits, and clean separation from the note-specific prompt/tool machinery.

### Rejected: single reconstructed text field plus revision

One `reconstructedText` string plus a revision counter would be simpler to store and render. However, it gives no reliable mapping from reconstructed text back to source ASR segments, so incremental note updates after pauses cannot reliably identify only the new speech, and a spoken self-correction that revises an earlier sentence has no block range to reopen. It also makes raw segment edits/deletes hard to reconcile. Rejected because the incremental-pause and faithful-correction requirements are central.

### Rejected: generalise the existing note job engine into transcript and note job kinds

Reusing `_NOTE_JOBS`, `_run_note_job`, locks and `live_note_job` SSE for both transcript reconstruction and note updates would reduce new scheduling code. But the existing note job contains note-specific windowing, tool definitions (`get_note_block`, `replace_note_block`, etc.), fact references, compaction and KV-cache continuation history. Generalising it risks destabilising that tested path and would confuse the UI's note job banner with transcript reconstruction status. Rejected in favour of a separate transcript job sharing only low-level locks/LLM helpers and serialization.

## Detailed design

### 1. Persistence model

Extend the `:Transcription` node with reconstructed-transcript fields, without changing existing raw `:TranscriptionSegment` semantics:

- `reconstructedText` (string): rendered plain-text/markdown-friendly transcript, built from blocks. Empty until the first successful reconstruction.
- `reconstructedRevision` (integer, default 0): monotonically incremented on each transcript commit (per committed window) so clients/jobs can detect changes and ignore stale snapshots.
- `reconstructedThroughSeq` (integer, default 0): highest raw segment `seq` included in a committed reconstruction; useful for progress/status and sync.
- `reconstructedBlocks` (JSON string on the node): ordered array of block objects:
  - `id`: stable UUID string
  - `order`: integer order within transcript
  - `speaker`: string (raw speaker label, may be empty)
  - `startSec`, `endSec`: floats anchored to source segments
  - `text`: reconstructed speech for this block (coherent sentence/paragraph; no batch-cut fragments)
  - `sourceSegmentIds`: array of raw segment ids covered by this block
  - `modifiedRevision`: integer transcript revision when this block's text/source last changed
  - `notedRevision`: integer `modifiedRevision` last incorporated into the note; `0`/absent means not yet in note

Rendered `reconstructedText` must be produced by a deterministic pure helper from the blocks, e.g. speaker paragraphs with a natural timestamp marker at the start of a speaker/thought block, never at artificial ASR batch boundaries. Raw segment timestamps supply natural anchors; rendering must not split a reconstructed block.

Raw `:TranscriptionSegment` rows gain one marker used by reconstruction:

- `reconstructedRevision` (integer, default 0): the transcript revision that last included this raw segment. **`0`/absent is the dirty/unreconstructed marker**; invalidating a segment resets it to `0`, and a successful commit sets included segments to that commit's new positive transcript revision. Dirty selection never compares this marker to the transcription's current revision by `<`, because older positive revisions remain valid for already-reconstructed segments.

Existing `consumedBy` / `consumedAt` remains for note consumption counts/UI compatibility. Block `notedRevision != modifiedRevision` is the authoritative selector for incremental note work; when a note commit covers a block, also mark its source segments consumed (`db_mark_segments_consumed`) and when a previously noted block is revised, clear note markers on its affected source segments so UI counts/actions reflect pending work. Deleting a note clears block `notedRevision` values (in addition to existing segment release) so the next note job can rebuild from the transcript.

Storage choice: block JSON on the `:Transcription` node avoids creating one Neo4j node per sentence/paragraph while keeping the transcript atomic and cheap to read with the transcription. All block-list mutations are read-modify-write inside the serialized per-transcription job path.

### 2. Reconstruction job

Add a transcript background job with state parallel to, but separate from, note jobs:

- Public status: `{transcriptionId, status, phase, revision, error, startedAt, finishedAt}`.
- Statuses: `queued`, `running`, `done`, `error`, `deferred` (matching existing job terminology where relevant; no note fields).
- Internal job map guarded by a lock; active transcript job per transcription is coalesced. Dirty storage marks cause exactly one debounced pass; if a pass starts while another is active, leave dirty so it runs again after completion.
- Jobs run via `asyncio.create_task`; socket loop never awaits LLM work. They yield (`await asyncio.sleep(0)`) at window boundaries like existing background jobs.
- Use the existing per-user serialization/lock plus per-transcription state so transcript jobs and pause-triggered note jobs cannot run concurrently and overwrite each other. The pause pipeline explicitly chains after any active transcript job and reconstructs any remaining dirty segments before starting the note job.

#### Input selection and windows

- Dirty raw segments are those with missing/stale `reconstructedRevision` or explicitly invalidated by raw edit/delete/correction updates.
- First pass: all unreconstructed raw segments, in `seq` order.
- Later continuous passes: only new/stale raw segments, plus a bounded tail of immediately preceding reconstructed blocks as context. The previous settled transcript tail helps merge sentences across batch boundaries and understand pronouns/self-corrections without re-summarising the whole session.
- Include the previous block overlap only inside the prompt; output replaces/adds only blocks covering the dirty input window. Do not duplicate unchanged settled blocks.
- Budget dirty segments using the existing live prompt/output budget helpers. Split large dirty input into sequential windows without splitting a raw segment; commit each window so progress is retained. A single over-budget raw segment fails with a clear `LiveNoteTooLong`-style bounded error rather than being silently dropped.

#### Prompt contract

Add a dedicated reconstruction prompt (in `live_notes.py` or a focused pure helper module; no DB imports) with system + user prompt. The prompt must state:

- You are reconstructing faithful speech from ASR batch chunks, **not summarising**.
- Merge fragments cut by ASR batch boundaries; repair sentence boundaries, punctuation, casing and spacing; keep speaker turns and natural timestamps.
- Preserve every substantive statement, name, number, decision, example and detail; do not add facts or commentary and do not omit speech merely because it is informal or repetitive.
- Honor spoken self-corrections and spoken editing instructions: if a speaker says "actually", "sorry, I meant…", "scratch that", "remove the last sentence", etc., rewrite the reconstructed speech to the corrected final wording/instruction result. Raw ASR segments remain unchanged.
- Translate nothing; keep original language.
- Output structured JSON blocks only, each with `speaker`, `startSec`, `endSec`, `text`, and `sourceSegmentIds` chosen from the provided raw segment ids. No markdown fences.

Validation on the response:

- Parse JSON and verify required fields/types; `sourceSegmentIds` must be a non-empty subset of the input window's ids; no unknown ids; times clamped/derived from source anchors; blocks non-empty.
- Merge/order returned blocks deterministically; if a source segment is omitted from output, retry/reject rather than silently dropping speech.
- Reuse the existing LLM reliability/retry path (bounded retry, degenerate decode guard) and log labelled timing. On failure, leave previous `reconstructedText`/blocks untouched, do not mark input segments reconstructed, report `error` on the transcript job, and do not run a pause-triggered note job on missing speech; retry on the next stored segment/edit/pause.

#### Block mutation rules

- Blocks with `notedRevision == modifiedRevision` and `modifiedRevision > 0` are settled: continuous reconstruction uses them only as context and must not rewrite them unless the speaker gives an explicit spoken correction/editing instruction targeting that preceding text, or a raw source segment they reference was edited/deleted/invalidated.
- Blocks in the unnoted tail may be revised/merged freely across new batches. When a settled block is legitimately revised, assign a new `modifiedRevision` equal to the new transcript revision and reset `notedRevision` (or leave it lower) so the next pause note re-includes it; clear note consumption markers on its source segments.
- When raw segments are deleted, remove their ids from affected blocks; if a block becomes empty, drop it. Reset `reconstructedRevision = 0` on every still-existing raw segment that fed an affected block, then reconstruct that block from the remaining raw source segments so deleted speech disappears from reconstructed text. When raw segment text is edited or correction rules change it, likewise reset the affected block's source segments to `reconstructedRevision = 0`, reopen the block, and schedule reconstruction.
- Each commit updates blocks, `reconstructedText`, `reconstructedRevision` (+1 per committed window), `reconstructedThroughSeq`, and marks included raw segments `reconstructedRevision`; it then publishes SSE and memory change notifications if appropriate. Raw segment rows themselves are never text-rewritten by reconstruction.

### 3. Continuous and pause orchestration

#### When `MEM_LIVE_BACKGROUND_SUMMARIZE=1`

- Repurpose the existing per-transcription `_CONTINUOUS` debounce machinery (`notify_live_segments_stored`, `_continuous_after_debounce`, `_kick_continuous_job`, `_schedule_continuous_if_dirty`, `clear_continuous_state`): after each stored raw segment it marks reconstruction dirty and debounces `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS` (keep env key/behavior; document new meaning). `_kick_continuous_job` starts a transcript job, **not** a note job. Active transcript job leaves dirty for the next pass; failures are logged and retried on the next trigger.
- No note job is started by segment storage. No automatic note updates while recording.
- Multiple transcriptions/users: preserve per-user serialization; coalesce per transcription; `clear_continuous_state` also cancels pending transcript jobs and deletes transcript job state when a transcription is deleted.

#### When `MEM_LIVE_BACKGROUND_SUMMARIZE=0`

- Segment storage does not start LLM work while the recording socket is open.
- On pause/stop, after tail segments are stored, queue drained, boundary marked, status set `paused`, gate ended/announced, schedule a background pause pipeline for that transcription:
  1. Run reconstruction for all unreconstructed/stale raw segments (chained after any active transcript job). If nothing is dirty, skip reconstruction.
  2. On reconstruction success, run the incremental note update over reconstructed blocks not yet noted.
  3. On reconstruction failure, report transcript job error, keep raw transcript untouched, and do not run the note job for missing speech.

#### Pause-triggered incremental note update

- Trigger server-side on every transition from recording to `paused`: explicit Pause branch after its existing tail flush/boundary/gate release, and Stop `finally` after it persists `paused` and announces gate release. The browser must no longer call `summarizeLive()` from the `paused` WebSocket message; server scheduling avoids duplicate jobs and browser-dependence.
- Selection for incremental mode (`mode="unconsumed"`): reconstructed blocks where `notedRevision != modifiedRevision` (plus any blocks reopened by corrections/edits), in order. If no blocks need `notedRevision`, no note job is created (no-op).
- Full rebuild mode (`mode="all"` / Rebuild note): use all reconstructed blocks, reset note markers/references as existing rebuild does, then note all blocks on commit.
- Note job input: feed reconstructed block text (coherent speech) to the existing note prompt/windowing/reference/tool machinery. Keep note output schema, references, compaction, KV-cache continuation, `live_note_job`/`live_note_updated` SSE and note Fact behavior unchanged. Adapt the prompt builder/adapter so it consumes block text as the new speech window and uses block source ids for `consumedBy`/marker updates.
- The note job marks covered blocks' `notedRevision = modifiedRevision` (and source segments consumed) only after a successful commit, per committed window, alongside existing note commit semantics. Failure leaves blocks unnoted for retry.
- Manual Update now while paused runs incremental (`unconsumed`); Rebuild runs full. While recording, both manual note actions are refused with a clear 409 and disabled in the UI; the note pane explains it updates when paused. Existing power users can still read the last paused note.
- Preserve current background-mode job/recording interaction rules where compatible: a note job already running when the user resumes may finish in background mode; default mode audio priority still defers/preempts LLM work on resume as existing gate rules specify. It must not trigger new note updates during recording.

### 4. API, SSE and detail contract

Extend `_live_detail` and relevant live routes:

- Detail response adds:
  - `transcript`: `{text, revision, updatedAt, throughSeq}` (built from transcription fields; empty text/revision 0 before first commit). Block metadata stays internal unless needed by tests/API.
  - `transcriptJob`: current transcript job snapshot (`{transcriptionId,status,phase,revision,error,startedAt,finishedAt}`) or idle status.
- List response may include transcript revision/updatedAt for sidebar status if needed; keep existing fields and `backgroundSummarize` compatibility.
- Keep `/api/live/transcriptions/{id}/status` available for tests/debugging but never poll it from the dashboard (existing no-polling rule).
- SSE events (published through existing `publish_db_event` user-scoped bus):
  - `live_transcript_updated`: `{transcriptionId, transcript:{text,revision,updatedAt,throughSeq}, blocks?}` on every committed reconstruction; payload must be a snapshot that updates the pane without a refetch. SSE handler ignores events for another active transcription.
  - `live_transcript_job`: transcript job status changes (`queued`, `running`, `done`, `error`, `deferred`) with `{transcriptionId,status,phase,revision,error,startedAt,finishedAt}`.
  - Existing `live_note_job`, `live_note_updated`, `live_gate_released`, `live_gate_state` contracts remain; note pane updates only after pause-triggered/manual note job commits, not from recording-time segment storage.
- Deleting a transcription clears in-memory transcript job/continuous state, cancels timers/tasks, deletes the node (which removes reconstructed fields) and resets note markers. Do not leak gates or tasks.

### 5. Dashboard UI

Transcription tab (`#live-pane-transcription`):

- Primary reconstructed transcript area (e.g. `#live-reconstructed-transcript`, or reuse `#live-segments` replaced by reconstructed renderer) renders `transcript.text` as speaker paragraphs with natural timestamps. Empty state explains speech reconstruction starts as audio arrives (or on pause if background mode is disabled).
- Raw ASR batch segments move below into a collapsible section (for example `<details id="live-raw-segments">` with a summary count) containing the existing raw segment list, timestamps, speaker and edit/delete actions. Raw rows remain stored and editable; edits/deletes invalidate affected reconstruction blocks and schedule a reconstruction pass (or pause pipeline).
- On `live_transcript_updated`, splice the new snapshot into the visible pane when the event's transcription id matches the active selection; preserve existing stale-selection/token guards so late SSE/detail responses cannot overwrite a newer selection. During an active raw edit, do not clobber an open edit field; apply on close/reload.
- Transcript job status/status line: show reconstructing/error state from `live_transcript_job` (subtle state line/banner) without blocking the recording meter or Start/Stop.
- Note pane: keep the existing note rendering and job banner; remove the optimistic client `summarizeLive()` call on the `paused` WebSocket ack since the server now triggers the pause pipeline. Controls:
  - While recording, Update now/Rebuild note are disabled and server endpoints refuse note updates with a clear conflict; Show note pane can still be viewed.
  - While paused, existing manual Update now/Rebuild note and timer/SSE handling stay; pause-triggered background note update will surface via `live_note_job` and `live_note_updated`.
- Keep all existing live stop/pause/resume correctness, gate-pending waits, stale-refresh/socket-ownership guards and SSE-only behavior.

### 6. Failure, cleanup and edge paths

- Reconstruction LLM failure/timeout/parse error: log ERROR with labelled job id/reason; keep previous transcript text/blocks and raw segments; do not mark dirty segments reconstructed; transcript job reports `error`; next segment/edit/pause retries. Never publish partial/invalid blocks.
- Note job failure after reconstruction: transcript remains; note markers unchanged for failed windows; existing note error banner/manual retry works; no infinite retry loop.
- Server restart: transcript blocks/raw markers persist in Neo4j; in-memory jobs/timers are gone. On next segment/pause/manual action, dirty detection runs reconstruction and then incremental note. Do not lose `reconstructedText` or block JSON from savepoints.
- Multiple rapid pauses/resumes and SSE reconnect: debounce/coalesce transcript jobs; pause pipeline idempotent (only unnoted blocks cause note work); ignore stale transcript SSE/refresh responses by id/revision/token; never reuse a prior gate-release event across cycles.
- Delete/edit transcription/segment/note during jobs: preserve existing locks/409 semantics (`A note update is running`, etc.); cancel/clear transcript job + continuous state on delete; invalidate blocks referencing deleted/edited raw segments; no orphan tasks.
- Corrections: inbound correction rules apply to raw storage as today; reconstruction reads stored text. Retroactive correction sweep that changes raw segment text invalidates affected `reconstructedRevision` and schedules reconstruction for affected transcriptions (or marks dirty for next pause if background mode is off).
- Security/auth/sharing: all transcript/reconstruction data stays scoped to the owning user/transcription; existing API auth/session/PSK rules and sharing audit rules apply to new fields/events unchanged; no transcript content leaks across user SSE bus (publish with user_id).

### 7. Concurrency, migration and retry rulings

These close the builder-review questions without changing the product direction:

- **Existing transcriptions / first reconstruction.** Existing transcriptions may already have raw segments marked `consumedBy` an existing note but no reconstructed blocks. When a block is first created after deployment, initialize `notedRevision = modifiedRevision` only if **every** raw source segment in that block was already consumed by a note at reconstruction time; otherwise set `notedRevision = 0`. To avoid mixed blocks, do not merge across raw pause boundaries or across a consumed/unconsumed consumption-state change when forming blocks. This prevents old consumed speech from being re-summarized while still including any new/unconsumed speech; no mass backfill is required.
- **Raw mutations versus active jobs.** Raw segment edit/delete endpoints serialize against transcript commits and return `409` while a transcript job is queued/running (`A transcript reconstruction is running. Wait for it to finish before editing segments.`). Deleting a transcription returns `409` while a transcript job is active, matching the existing note-job guard, then clears all transcript job/continuous state and node fields on success. The retroactive correction sweep runs under the maintenance lock; if any affected transcription has an active transcript job it refuses with `409` before applying changes; otherwise it invalidates affected blocks/segments atomically and schedules reconstruction (or leaves dirty for the pause pipeline).
- **Manual note actions while paused/reconstructing.** While recording, `POST .../summarize`, `POST .../reprocess` and the UI buttons remain refused/disabled. While paused: if a transcript job is queued/running, return `409` naming transcript reconstruction (UI waits/refreshes through SSE); if no transcript job is active but dirty raw segments exist, queue/run the same serialized reconstruct-then-note sequence (reconstruction first, note only after it commits) and return a queued/202 response; if clean, run the existing incremental/full note job immediately. No manual action may summarize stale or missing speech.
- **Audio priority and cancellation apply to transcript jobs too.** Transcript LLM calls use the same `LivePriorityGate` assertions and LLM cancellation registration as note jobs. In default mode (`MEM_LIVE_BACKGROUND_SUMMARIZE=0`), if recording resumes while pause-triggered reconstruction is in flight, cancel/defer reconstruction exactly like a note job: current uncommitted window is not marked reconstructed or committed, dirty markers remain, job reports `deferred`, and the pause pipeline does not run its note stage. Committed earlier windows stand. In background mode, reconstruction may continue while recording as the debounced job allows.
- **Raw edits/deletes and paused note refresh.** Editing or deleting a raw segment invalidates all still-existing raw segments that fed its block so reconstruction re-derives the block from remaining raw text; deleted speech disappears from reconstructed text. Apply this under the serialized mutation guard. After reconstruction commits, if the transcription is currently `paused` (not recording) and the mutated speech reopened block revisions, automatically chain the incremental note update (in both background modes) so the paused note reflects the correction; while recording, only reconstruct (in background mode) and leave the note update for the next pause.
- **Dirty predicate and retry state are explicit.** A raw segment is dirty iff `reconstructedRevision` is absent/0 or explicitly invalidated; valid segments keep their positive creation revision. Failed/cancelled windows leave their input segments dirty/0 and old blocks untouched; later segment/edit/pause triggers retry.

## Test and verification surface

- Pure helper tests (`tests.test_live_notes`):
  - Reconstruction prompt includes faithful/no-summary, batch-boundary repair, speaker/natural timestamp, spoken self-correction/editing-instruction rules, no invented content, JSON block schema.
  - Renderer from blocks → speaker paragraphs with natural timestamps; stable ordering; no split mid-block; raw text untouched.
  - Block/source validation: reject unknown/missing source segment ids, empty output, invalid times, oversized segment; retry/error semantics.
  - Window selection: dirty raw segments only, context tail bounded, settled blocks read-only unless spoken correction/raw invalidation; block `notedRevision`/`modifiedRevision` transitions.
  - Note input adapter: incremental selection from unnoted/reopened blocks, full rebuild all blocks, references/tools/KV behavior preserved.
- Manager/persistence tests:
  - `notify_live_segments_stored` starts transcript job rather than note job in background mode; flag off stores nothing extra and pause pipeline reconstructs then notes.
  - Pause/stop server-side trigger schedules reconstruction-then-incremental-note exactly once; tail boundary/gate release ordering preserved; failed reconstruction skips note; no-op when no new speech.
  - Transcript job commit atomically updates fields/blocks/segment markers/revision and publishes `live_transcript_updated`; note commit marks notedRevision/consumed; failures leave previous transcript intact.
  - Deletion/raw edit/delete/retroactive correction invalidation and re-derivation from remaining raw segments; existing consumed-speech migration sets `notedRevision` without re-summarizing; raw mutation endpoints 409 while transcript job active; manual note actions defer to/chains reconstruction when dirty; cleanup clears timers/jobs; per-transcription serialization prevents concurrent transcript/note writers.
- API/SSE tests: detail/list shapes, `live_transcript_updated` / `live_transcript_job` payloads and user scoping, manual note while recording returns 409 and UI disabled, existing note/gate SSE regressions, no `/status` polling in dashboard.
- Dashboard JS harness tests: reconstructed primary pane + collapsible raw segments; transcript SSE updates active selection only; ignores stale id/revision; open raw editor protected; summary auto-call on `paused` removed; recording-time note buttons disabled; paused note job/SSE rendering; socket/stale guards still pass.
- E2E Playwright rerun after deployment:
  - Full 182.656 s sample yields reconstructed transcript covering all audio including final tail (8 ASR batches reconstructed), live transcript updates during recording, **zero** note jobs/notes while recording.
  - On pause, server triggers exactly one background incremental note job; note updates over SSE; pause UI settles correctly; test recording cleanup works.
  - Second pause/resume cycle verifies incremental note input and reconstructed transcript continuity; background-mode-off run verifies reconstruction runs on pause before note; paused raw edit/delete removes speech and refreshes note without re-summarizing unchanged speech.

## Left to the builder

- Choose exact module/file placement for transcript-job code and prompt/parse helpers while keeping `live_notes.py` dependency-light and `live_manager.py` as manager; add no DB driver imports to tests.
- Choose compact concrete prompt wording and JSON block schema field names consistent with existing note parser conventions; keep JSON validation strict.
- Choose exact SSE payload size/shape (full text snapshot is expected; omit internal block metadata unless needed) and whether transcript job status is folded into detail/SSE docs.
- Implement block JSON read-modify-write/transaction/commit details with existing Neo4j helpers and `_JOB_LOCK`/`_user_lock` style; ensure atomic revision increments and no lost updates.
- Add UI styling/placement for the reconstructed pane and `<details>` raw section consistent with `dashboard.html`'s existing CSS/mobile layout.
- Adapt existing note prompt builder minimally to accept reconstructed block text/source mapping without changing its note-specific rules, tools, references or KV history behavior.
