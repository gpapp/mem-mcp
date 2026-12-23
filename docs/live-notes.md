# Live notes

Moved verbatim from AGENTS.md. The hard rules stay in AGENTS.md; the full account lives here.

## Live Notes

Live notes turn microphone audio into a reconstructed continuous transcript and
one growing, enriched note per session. The browser captures 16 kHz mono audio
with the vendored worklet, streams it through mem-mcp to `asr-mcp`, and stored
ASR batches are reconstructed into faithful speaker-paragraph speech. The note
(`Fact` in category `Notes`) updates in the background only when recording
transitions to **Paused** (Pause or Stop), from the reconstructed speech since
the previous pause.

### The data model, and why the transcript is not in Qdrant

| store | holds |
|---|---|
| Neo4j `:Transcription` | `userId`, name, language, status, optional `clientId`/`contextId`, timestamps; reconstructed transcript fields `reconstructedText`, `reconstructedRevision`, `reconstructedThroughSeq`, `reconstructedBlocks` (JSON) |
| Neo4j `:TranscriptionSegment` | `(transcriptionId)-[:HAS_SEGMENT]->(segment)`, `seq`, `startSec`/`endSec`, speaker, text, `boundary`, `consumedBy`/`consumedAt`, `reconstructedRevision` (dirty marker) |
| Neo4j `:Fact` | the note itself, category `Notes`, `(fact)-[:FROM_TRANSCRIPTION]->(:Transcription)` |
| Neo4j edge | one-way `(:Fact)-[:REFERENCES]->(:Fact)` for every fact the note cites |
| Qdrant | the note only, through the ordinary fact write path |

**The raw transcript is Neo4j-only and is never embedded.** It is evidence, not
a summary: embedding every segment would make a search for a phrase return the
transcript instead of the note, and the note is the durable artefact. A note is
an ordinary fact, so it is searchable, visible in Memories and Graph, and
included in every savepoint without a special case. Raw `:TranscriptionSegment`
rows are also **never rewritten by reconstruction** — they remain verbatim,
editable and deletable evidence; the reconstructed speech lives separately in
the transcription's blocks and `reconstructedText`.

**`REFERENCES` is one-way and deliberately not `db_link_facts`.** That helper
creates a symmetric pair of edges, which would make every cited fact appear to
cite the note. The note's reference set is replaced on each successful commit,
so a fact the model stops citing disappears from the note's badges.

### Audio priority, transcript reconstruction and background mode

`LivePriorityGate` in `live_notes.py` states the audio policy. The default
(`MEM_LIVE_BACKGROUND_SUMMARIZE=0`) is **audio always wins: no LLM or embedding
call may run while a recording socket is open.** The startup option
`MEM_LIVE_BACKGROUND_SUMMARIZE=1` lifts that restriction on hosts with VRAM
headroom for both the live and ASR models (recommended 16–24 GB cards). The
variable name and the `backgroundSummarize` API field are kept for
compatibility, but the flag now permits **continuous transcript reconstruction**
while recording — never continuous note updates.

**Default mode (`MEM_LIVE_BACKGROUND_SUMMARIZE=0`):**

- The WebSocket proxy calls `begin_recording` before it opens the upstream
  connection and `end_recording` in its `finally`. **Pause releases the gate**
  (after the segment writer has drained) and resume calls `begin_recording`
  again — a resume is a recording start, not a reconnect. Leaving the gate set
  across a pause made every pause-triggered job answer 409 while the microphone
  looked closed.
- `begin_recording` bumps a generation and invokes the registered LLM-phase
  cancellation callback. `register_llm_cancel` is accepted only when no
  recording is open, so a job that is already inside `get_llm_response` is
  cancelled and one that is between windows is stopped by its own generation
  check.
- Transcript and note jobs capture the generation when they start and re-check
  it **immediately before every commit**. A changed generation aborts with
  `deferred`: the current window is not committed or marked, earlier windows
  stay committed, and the pause pipeline does not run its note stage when
  reconstruction is deferred. This also covers a quick pause → resume while
  pause-time reconstruction is still in flight.
- Each note commit is short, contains no LLM call, and runs under
  `asyncio.shield` so a microphone that starts during the final Qdrant/Neo4j
  write cannot tear the stores apart. Transcript window commits are synchronous
  (`db_commit_transcript_revision` is called without an intervening `await` in
  `_refresh_transcript`), so no microphone start can interleave with the
  transcription write. The shielded note write is the one place where
  processing briefly outlives the arrival of audio, and it is bounded by the
  commit rather than the model call.
- `MEM_LIVE_UNLOAD_ON_RECORD=1` evicts `MEM_LARGE_MODEL` when recording starts.
  asr-mcp and Ollama share a 4 GB card; the task is never awaited, so the
  microphone never waits on an HTTP round trip to Ollama.
- Segment storage never starts LLM work while recording:
  `notify_live_segments_stored` returns immediately and creates no task. Dirty
  raw segments wait for the pause/stop pipeline, which reconstructs them and
  then updates the note.

**Background mode (`MEM_LIVE_BACKGROUND_SUMMARIZE=1`):**

- Recording no longer cancels or invalidates background jobs: `begin_recording`
  does not bump the generation or invoke a cancel callback, `assert_idle` and
  `register_llm_cancel` allow work while a recording is open, and `_still_current`
  / commit paths use `blocks_work()` (False in this mode). Pause and resume
  therefore leave an in-flight reconstruction running instead of deferring it.
- **Stored segments trigger continuous transcript reconstruction.** After every
  successfully stored segment the WebSocket writer awaits
  `notify_live_segments_stored(transcription_id, user_id)`, which marks the
  transcription dirty and schedules one debounce task per transcription
  coalesced by `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS` (default 1500 ms). When the
  debounce fires, `_kick_continuous_job` starts `start_transcript_job` —
  **never a note job** — if no reconstruction or note job is active; a job that
  is already queued or running leaves the transcription dirty, and the `finally`
  hook (`_schedule_continuous_if_dirty`) arms the next pass after it finishes.
  A start refusal (no speech, `LiveNoteTooLong`, unexpected error) is logged at
  WARNING rather than raised into the segment writer loop.
- **No note updates run while recording.** Automatic updates are not triggered
  by segment storage, and manual `POST .../summarize` / `.../reprocess` are
  refused with `409` (`RecordingActiveError("Note updates run when the recording
  is paused.")`), as is `.../regenerate` (`RecordingActiveError("Transcript
  regeneration runs when the recording is paused.")`), in both background
  modes; the dashboard disables
  **Update now** and **Rebuild note** while recording. A note job already
  running when recording resumes may finish in background mode, as before, but
  it starts no new note pass until paused.
- No models are unloaded for recording or background reconstruction:
  `_unload_live_model` is a no-op and `_call_live_llm` skips `_unload_asr`, so
  live and ASR stay resident and compete only through normal GPU scheduling.
  `MEM_LIVE_UNLOAD_ON_RECORD` is ignored in this mode.
- `GET /api/live/transcriptions/{id}` still exposes `backgroundSummarize: true`
  for compatibility and gate-wait behavior, but the dashboard keeps note actions
  disabled during recording in both modes. Background reconstruction jobs remain
  asyncio tasks: they await HTTP/database calls and yield with
  `await asyncio.sleep(0)` at window boundaries so the recording WebSocket keeps
  forwarding audio. A background job does not change the transcription row from
  `recording` to `processing`, and its final status never overwrites
  `recording`.
- **Every committed note publishes `live_note_updated`** via
  `_note_update_payload`, carrying the committed note snapshot (`id`, `name`,
  `text`, title-only `references`) plus the `transcriptionId` and consumed
  `segmentIds`. Note commits now come from pause-triggered or paused manual note
  jobs, not from recording-time segment storage. The dashboard's
  `onLiveNoteUpdated` ignores events for another transcription and replaces the
  visible `liveDetail.note` in place (title, text, references) and re-renders,
  while `live_note_job` and the terminal detail refresh still sync the full
  transcript. A publish failure is logged at WARNING and never fails the
  already-written commit.
- **Every committed reconstruction publishes `live_transcript_updated`** after
  the revision-guarded commit, carrying a snapshot
  `{transcriptionId, transcript:{text, revision, updatedAt, throughSeq}}`
  (block metadata stays internal). Transcript job lifecycle publishes
  `live_transcript_job` with
  `{transcriptionId, status, phase, revision, error, startedAt, finishedAt}`;
  both events are user-scoped on `publish_db_event` and a publish failure is
  logged at WARNING without failing the committed work.
- **KV-cache continuation.** Each transcription keeps an in-memory conversation
  of `system + prior user prompts + canonical assistant note JSON`
  (`assistant_note_turn`, stable key order, no tool calls or extra keys). The
  next prompt is appended as the newest user message, so Ollama reuses the
  longest common prefix across consecutive jobs. `_call_live_llm` hands the
  seed to `LLMCall` (`core/llm_harness.py`), which inserts it after the system
  message; a retry calls `reset()` on the same conversation, rebuilding from
  the same seed rather than inheriting failed tool turns (and keeping the
  conversation id that ties the retry to the call it replaces), and
  lookup/tool messages are never retained in the canonical history. The cache is bounded by counting
  `live_history_chars` into `live_output_budget(history_chars=...)`, and the
  call is labelled `live_note <id> wN/M`; `get_llm_response` logs a labelled
  call's Ollama timing at INFO with `prompt_eval_count`, which is the
  prompt-cache receipt showing how much of the prefix Ollama reused.
- **Invalidation/reset rules.** The cached history is dropped when the note
  fingerprint (`name`/`text`/sorted reference ids), note id, scope
  (client/context ids and resolved names), model, or user changes, and on
  **Rebuild note**, note deletion (`release_note_segments`), transcription
  deletion (`db_delete_transcription`), or context-budget overflow. An overflow
  resets to a fresh full prompt (empty seed) and logs at INFO before retrying
  the budget check; if it still does not fit, the window fails without
  consuming. A restart loses the history safely because the graph remains the
  authority; the next job starts from the committed note.

### Reconstruction pipeline and block revisions

**The reconstructed transcript is separate from both the raw segments and the
note.** `live_transcript.py` is a pure, dependency-light module owning the
reconstruction prompt, strict parser, deterministic renderer and the adapter
that feeds blocks to the note machinery. `live_storage.py`,
`live_corrections.py`, `live_jobs.py` and `live_pipeline.py` own persistence
and the serialized jobs behind the `live_manager.py` facade; `live_notes.py`
remains stdlib-only.

- **Prompt contract.** `RECONSTRUCT_SYSTEM_PROMPT` tells the model this is
  faithful reconstruction, not summarising, and explicitly requires editing
  rather than copying the raw ASR verbatim: preserve every name, number, date,
  decision, example and detail; merge fragments cut by ASR batch boundaries and
  repair sentence boundaries, punctuation, casing and spacing, encouraging
  proper punctuation and paragraph breaks for new thoughts and topic shifts
  while keeping speaker turns and natural timestamps; never split or merge across a raw pause
  boundary or a consumed/unconsumed note-state change; correct grammar and
  allow light text styling (punctuation, capitalisation, paragraph breaks) to
  remove spoken-language artefacts such as filler sounds, false starts,
  abandoned fragments, hesitations and restarted/repeated phrases without
  summarising or adding markdown; removing these artefacts is explicitly
  required and is not omitting speech; correct likely ASR mishearings when
  surrounding context makes the intended name, number, technical term or
  foreign word clear (without inventing facts or changing what was said); do
  not invent content or omit substantive speech; keep the original language;
  and apply spoken self-corrections / editing instructions (`actually`,
  `sorry, I meant…`, `scratch that`, `remove the last sentence`) by rewriting
  the reconstructed speech to the corrected final wording while raw segments
  stay verbatim. The prompt does not embed ephemeral recording excerpts as
  examples and is language-agnostic (one generic prompt for every recording
  language). The model returns JSON only
  in the schema `{"blocks":[{"speaker","startSec","endSec","text",
  "segmentIndexes":[1]}]}` plus optional `priorBlockIndexes` /
  `droppedPriorBlockIndexes` for editable prior blocks; the prompt numbers raw
  segments 1..N instead of showing UUIDs because the configured small model
  reliably copies short indexes but not long ids. `parse_reconstruction_result`
  resolves those indexes to raw segment ids (and still accepts legacy
  `sourceSegmentIds` / `droppedBlockIds` answers) before strict validation. The
  LLM call also sends Ollama's native JSON-schema mode
  (`build_reconstruct_response_format`, bounded to that window's and prior
  tail's counts) so it cannot omit required fields, emit empty text, invent
  out-of-range indexes or return truncated/unquoted JSON (models that reject a
  format request fall back to plain prompting, with the strict parser still
  guarding the commit). If a prior-aware answer still fails validation twice,
  `_refresh_transcript` retries once with the dirty window only (prior blocks
  untouched) so a small-model slip does not block the transcript or the
  pause-triggered note pipeline.
- **Forced language.** A transcription can be set to `auto` or a forced
  ISO 639-1 code (`hu`, `en`, ...); the chosen language is sent to asr-mcp as
  the WebSocket `language` query parameter instead of detecting per stream.
  The Live toolbar loads the backend's language list from
  `GET /api/live/languages` (a token-authenticated proxy of asr-mcp's
  `/api/asr/languages`, with a small offline fallback that includes Hungarian)
  and disables the selector while recording. When a forced language is set,
  both the reconstruction prompt and the note prompt carry a `LANGUAGE
  DIRECTIVE` telling the LLM to write that output in the selected language and
  not translate it; `auto`/empty adds no directive.

- **Windows and context.** Dirty raw segments are selected by
  `reconstructedRevision` absent/0 in `seq` order, split by existing
  `segment_windows` without splitting a raw segment, with split points at raw
  boundary or `consumedBy` state changes. Each prompt includes only the recent
  prior block tail (the last two blocks) as editable blocks for continuation,
  merge or explicit spoken corrections numbered 1..M; no long read-only
  previous transcript is sent because the small live model copied earlier
  sentences into new blocks as hallucinations. The parser also rejects a block
  that repeats a long verbatim fragment from an unreferenced prior block or
  expands far beyond its source speech, which triggers the raw-only retry
  before a bad block can be committed. Calls use the existing LLM reliability
  path (`_call_live_llm`, labelled `live_transcript <id> wN/M`).
- **Strict validation.** `parse_reconstruction_json` rejects unknown, missing,
  duplicated or cross-boundary source ids, mixed consumed-state coverage, empty
  text and invalid types, anchors/clamps times to source spans, and raises
  `LiveNoteError` on an unusable answer; failures leave the previous transcript,
  blocks and dirty markers untouched and report `error` on the transcript job.
  A source segment omitted by the model is never silently dropped.
- **Persistence and rendering.** A successful window writes the transcription
  node under a revision guard (`coalesce(t.reconstructedRevision, 0) =
  baseRevision`, `reconstructedRevision` +1 per committed window), replaces only
  blocks intersecting that window's source segments, preserves retained blocks'
  order, recomputes deterministic `reconstructedText` via
  `render_reconstructed_text` (`[mm:ss] Speaker: text` speaker paragraphs), and
  sets `reconstructedThroughSeq` monotonically. In a separate Neo4j statement
  (`db_commit_transcript_revision` uses a second `s.run`), included existing
  raw segments are stamped with the new positive `reconstructedRevision`;
  `_refresh_transcript` then separately clears consumption markers for reopened
  source segments and publishes the SSE snapshot. These are not one
  transaction, so a failure between statements can leave the transcript node
  committed while raw segment markers remain dirty. Raw segment text/speaker are
  never rewritten.
- **Block schema.** Each block in `reconstructedBlocks` JSON carries `id`
  (UUID), `order`, `speaker`, `startSec`, `endSec`, `text`,
  `sourceSegmentIds`, `modifiedRevision` and `notedRevision`. A raw segment's
  `reconstructedRevision` marker is `0`/absent when dirty/unreconstructed and is
  set to the commit's positive transcript revision when included; **never test
  dirtiness by comparing it to the transcription's current revision** — an older
  positive revision stays valid as the transcript advances.
- **Incremental note selection.** Block `notedRevision != modifiedRevision` is
  the authoritative selector for unconsumed note input. `start_note_job` reads
  blocks via `db_list_transcript_blocks`, maps them with
  `blocks_to_note_segments` (block id as segment id, `sourceSegmentIds`,
  `boundary=True`), and commits `notedRevision = modifiedRevision` (guarded to
  the revision actually used) plus source-segment `consumedBy`/`consumedAt`
  markers only after the note write succeeds. Rebuild `mode="all"` resets the
  markers and notes all blocks, unless the note is already up to date and the
  request is not forced (see "Status, rebuilds and restarts"). Note schema,
  references, compaction, tools and continuation history are unchanged.
- **First reconstruction migration.** Existing transcriptions can have raw
  segments already `consumedBy` an old note but no blocks. When a block is first
  created, `notedRevision = modifiedRevision` only if **every** raw source
  segment in that block was already consumed at reconstruction time; otherwise
  `notedRevision = 0`. Blocks never merge across consumed/unconsumed state
  changes, so old consumed speech is not re-summarised while new speech still
  is.
- **Settled blocks and revisions.** A block with
  `modifiedRevision == notedRevision > 0` is settled and appears only as context;
  a spoken correction or raw invalidation that reopens it gets a new
  `modifiedRevision` and `notedRevision = 0` (or lower), clearing note markers
  on its affected source segments so the next pause/manual note re-includes it.
- **Raw edits, deletes and corrections.** Editing or deleting a raw segment
  invalidates every still-existing source segment that fed an affected block
  (resetting `reconstructedRevision = 0` and clearing its note markers), strips
  changed/deleted ids, drops empty blocks and immediately commits a revision so
  deleted speech disappears from `reconstructedText`, then reconstructs from the
  remaining raw text. While recording in background mode, reconstruction
  reschedules through the debounce; with background mode off it stays dirty for
  pause. Whenever no recording is active (the gate is free, whatever the
  transcription status), reconstruction commits and then automatically chains
  the incremental note update so the note reflects the correction without
  re-summarising unchanged speech.
- **Guards.** Segment edit/delete returns `409` while a transcript job is
  queued/running (`A transcript reconstruction is running. Wait for it to
  finish before editing segments.`). Deleting a transcription returns `409`
  while recording, while a transcript job is active, or while a note job is
  queued/running, and on success clears transcript job, continuous scheduler,
  pause pipeline and note-history state plus the node fields. Manual note
  actions while paused: an active transcript job answers `409`; dirty segments
  with no active job queue the serialized reconstruct-then-note pipeline and
  answer `202`; clean input runs the existing incremental/full note job. The
  retroactive correction sweep's route check is client-wide
  (`transcript_jobs_active_for_client`): it refuses `409` if **any**
  transcription for that client has an active transcript job, even one the
  rules would not touch. Otherwise `db_apply_corrections_to_client` rewrites
  each affected segment in its own session (counting per-segment errors) and
  then invalidates affected segments/blocks per affected transcription on a
  best-effort basis, without an atomic rollback across them, and schedules as
  above.
- **Pause/stop trigger.** Both the explicit Pause branch (after tail flush,
  boundary mark, status `paused` and gate release) and Stop's `finally` schedule
  the pause pipeline server-side; the browser no longer calls `summarizeLive()`
  on the `paused` WebSocket ack. `_run_pause_pipeline` chains after any active
  transcript job, reconstructs dirty segments, and only on success with
  unnoted blocks starts and awaits one incremental note job. If reconstruction
  fails, errors or is deferred (including a resume in default mode), the note
  stage does not run; no unnoted blocks is a no-op, and repeated schedules
  coalesce (a pending `all` rebuild wins over `unconsumed`).

### The audio context must be created before any other await

`LiveCapture.start()` calls `_ensureAudio()` **first**, before `getUserMedia` and
before the WebSocket connect, and both of those waits are why. Chrome grants a
page a *user activation* when the Start button is clicked, and any `await`
spends it. An `AudioContext` created after the permission prompt therefore
starts in the `suspended` state — and a suspended context never runs the audio
graph, so the worklet's `process()` is never called, the worklet posts nothing,
asr-mcp never sees a turn, and **not one byte reaches the socket**. There is no
exception and no console error anywhere: the recorder looks live, the socket is
open, and the transcript is empty forever. This is not a hypothesis — asr-mcp's
own `static/live.js` documents it, and its `ensureAudio()` throws rather than
proceeding on a context that is not `running`.

Two habits keep it fixed, and neither is optional:

- **`_ensureAudio()` throws when `state !== 'running'`** after `resume()`, with a
  message naming the browser's audio permission. Refusing is the only behaviour
  that produces a visible failure; continuing produces the silent one.
- **Silence is counted, at both ends.** `blocksSent` is incremented in `_sendPcm`,
  and `_watchForSilence()` emits `silent` after 12 s with no block, which
  `startLiveRecording()` toasts. `gui.py` counts `audio_blocks` in the proxy's
  receive loop and `audio_watchdog` logs a WARNING after
  `_LIVE_AUDIO_WARN_SECONDS` (20) if none arrived, and the `recording stopped`
  line carries `audioBlocks=` — so a recording that captured nothing explains
  itself in the log rather than being indistinguishable from a quiet room.
  `AudioWatchdogTests` pins the counter to the *forwarded* path and the
  watchdog's start/cancel pair; `LiveCaptureAudioOrderTests` drives `start()`
  against a fake audio graph and asserts the context is created before the
  microphone and the socket, and that a stuck context refuses before the socket
  opens. Both were mutation-checked by swapping the two calls back.

### The level meter says whether audio is actually flowing
`#live-state` says "Recording"; it used to say nothing about whether the
microphone was producing anything, and a recorder that is open but silent is
indistinguishable from a quiet room.

- **The level comes from the block that was sent, not from a separate probe.**
  `LiveCapture._connectWorklet` computes an RMS over the same `data.pcm` the
  worklet posted and the socket was just handed, so the meter cannot show audio
  the socket never received. The worklet posts 16-bit PCM, so the RMS is scaled
  by `/ 32768` before it is a fraction.
- **It is muted while paused and cleared when the capture ends.** `paused` gates
  the emit (the block is not sent then either), `pausing` clears the meter, and
  `stopped` / `closed` / `error` all funnel through `onLiveCaptureStopped`,
  which clears it too — one clear covers all three exits.
- **It is throttled to every fourth block.** A DOM write per 32 ms block is more
  refresh than a five-bar meter can express.
- **The meter is dark until a capture sends.** `opacity: 0` in the stylesheet,
  with `.on` added by `setLiveVu`; a meter that glows while nothing is recording
  is indistinguishable from one that works.
- **`LiveLevelMeterTests` pins the shape**, including that the level is computed
  after `_sendPcm` and gated on `!this.paused`.
- **A rejected turn says so.** When asr-mcp's speech gate rejects a turn it
  answers `empty` with the Silero `speech_score`, and the dashboard shows that
  score in `#live-state` instead of dropping the message. One rejected turn is
  ordinary (a cough, a door), but a session where every turn is rejected
  otherwise looks live -- meter moving, socket open -- and stays empty forever
  with no explanation. `LiveTranscriptPanelTests` pins the scored and unscored
  wording and that the recording keeps running.

### Listenable samples when the recogniser does not hear you
The meter proves blocks were produced, not that the recogniser heard speech, and
a VAD-rejected turn leaves no audio behind. `MEM_LIVE_SAVE_AUDIO=1` tees the PCM
the proxy forwards to asr-mcp into `live-audio-<transcriptionId>-<timestamp>.wav`
under `LOG_DIR` (16 kHz mono, the 8-byte legacy frame header stripped). That is
the audio Silero actually judged, so playing it separates the two halves:
speech-like audio points at the recogniser, over-levelled or garbled audio at the
worklet's levelling. `WavSampleWriter` reserves the header and rewrites its sizes
on close; a file cut mid-recording keeps zero sizes and will not play. Off by
default: it grows with the length of every recording.

### Conditioning the audio before the recogniser judges it
`MEM_LIVE_HIGHPASS_HZ` (default 0, off) runs a second-order Butterworth
high-pass over the forwarded microphone PCM, leaving the legacy frame header
alone. It exists because Silero's gate judges **what we forward**, and a
bass-heavy capture chain can put almost all energy below 200 Hz while a human
still calls the recording clear. Measured on a real USB-mic sample: 93.5% of the
energy under 200 Hz scored Silero 0.18 (the gate needs 0.30), while the same
audio high-passed at 200 Hz scored 0.46. Values of 150-200 Hz are the useful
range; Whisper loses nothing from the removed band because telephone speech is
300-3400 Hz - checked on that same sample, whose Whisper transcript stays
correct after the 200 Hz filter. `HighPassFilter` keeps its biquad state across blocks, so a stream
is filtered exactly as if it were one array, and the saved WAV above holds the
conditioned audio the recogniser actually heard.

### A pause ends the stream; it does not hang up on it

Pausing used to send the last audio block, sleep 0.8 s, and close the upstream
socket — and the user reported exactly what that does: *"It seems like the voice
is cut off at pause."* Two independent mechanisms in asr-mcp make a bare close
lose the tail, and both are invisible from our side:

- **A turn ends on audio, never on a clock.** `TurnDetector` closes an utterance
  after 10 consecutive 32 ms frames below the end threshold — **320 ms of
  sub-threshold audio** — so a client that simply stops sending leaves the
  utterance open until `detector.flush()` runs at disconnect. There is no
  wall-clock end-of-turn.
- **The flushed transcripts then go nowhere.** asr-mcp *does* flush and decode
  that tail on disconnect, but `websockets` discards data frames after a local
  close, so the transcripts were written to a socket nobody was reading. asr-mcp
  swallows its own send failure, so nothing was logged at either end.

`pause_flush_frames()` in `live_notes.py` builds the only robust sequence, and
**the order is load-bearing**:

1. `MEM_LIVE_TAIL_SILENCE_MS` (default **480**) of real digital silence as legacy
   mic frames, which closes the detector's turn by hangover. Under 320 ms the
   turn is still open and the next step discards it.
2. The 24-byte `MSG_FLUSH` control frame (`b"LVT1"` + version 1 + type 2 + 20
   zero bytes), which breaks asr-mcp's receive loop and releases the coalescer's
   held turn **immediately** — its merge window is a wall-clock second, so
   waiting it out would make every pause feel stuck.
3. Read until `{"type": "stats"}`, **then** close.

**Flushing first is wrong, not merely different.** `MSG_FLUSH` sets
`remote_flushed = True`, which makes asr-mcp skip `detector.flush()` — an
explicit flush is meant for a client that already endpointed its own turns, so
sending it while the detector still holds an utterance throws that utterance
away. Silence-then-flush is the sequence asr-mcp's own clients use
(`static/live.js`, `asr-client/live_client.py`).

`stats` is the **only** end-of-stream ack the protocol has: it is sent after
`queue.join()`, i.e. after every queued turn has been decoded. So the proxy's
`asr_reader` takes a `drained` event, `close_upstream(wait_tail=True)` awaits it
for `_LIVE_TAIL_DRAIN_SECONDS` (20; asr-mcp's own clients allow 30) **before**
closing, and the reader sets it in a `finally` as well as on `stats` — otherwise
a stream that ended without an ack would hold every pause for the full timeout.
The event is re-created per connection: a reused one would let the next pause
return before its own tail had been transcribed.

`PauseTailTests` calls the builder (frame count, order, 24-byte shape, channel 0,
all-zero PCM, the 320 ms…2 s silence window, `silence_ms=0`) and reads the one
call site for the order the behavioural test cannot see: flush frames → await
the ack → close. Both halves were mutation-checked (closing first, and deleting
`drained.set()` from the `stats` branch alone).

### Stop flushes the tail and always finishes cleanup

Stop uses the same tail sequence as pause: the shared `finally` calls
`close_upstream(wait_tail=True)`, so the open final utterance gets the silence,
`MSG_FLUSH` and bounded `stats` wait before upstream closes (not a bare close
that discards it). A failed flush or drain timeout is logged and cleanup still
proceeds; the drain is bounded by `_LIVE_TAIL_DRAIN_SECONDS` and `queue.join()`
by 5 s.

Forwarding to the browser is best-effort and stays before parsing/queueing so
live latency is unchanged, but a failed `send_text`/`send_bytes` (for example the
browser closed its socket) must not abort the reader: it disables only further
forwards, and later upstream messages are still parsed — so the decoded tail is
queued/stored and `stats` still sets `drained`. The forward-failure warning is
logged once, not per message; a send that succeeds and a later one fails behaves
the same. `asyncio.CancelledError` still re-raises and is never classified as an
ordinary browser disconnect. `LiveCapture.stop()` likewise keeps its safety
`ws.close()` fallback at `LIVE_STOP_CLOSE_GRACE_MS` (40 s), longer than the
server's bounded stop cleanup (20 s tail drain + 6 s reader wait + 5 s
writer/queue join), so a normal stop lets the server deliver the tail and close
first while a stuck socket is still bounded.

Because a stopped socket can outlive its capture for that grace window,
`_openSocket` makes each socket handler check ownership (`this.ws === ws`). A
late open/error/message/close from a socket that no longer owns `this.ws` is
ignored: it cannot change `active`, tear down a newer capture's audio, or
dispatch through the newer session's handlers. A late open of an orphaned
CONNECTING socket also closes that orphan before rejecting its own stale start.
`LiveCapture.start` records an attempt id, so a rejected stale start skips its
stop/error cleanup and cannot tear down a newer capture; the dashboard only
stops a stale start that actually landed if its attempt is still current. The
active socket's own `error`/`close` still emits normally, and an intentional
`stop()` clears state and emits `stopped` once before the server's delayed close
arrives (which is then ignored). `StopCleanupTests` drives a browser send failure
— including an earlier success followed by failure — with a tail transcript +
stats after flush (tail stored before `paused`, cleanup finished, warning-once,
no tail-loss/drain-timeout warning) and pins `CancelledError` propagation;
`LiveCaptureAudioOrderTests` pins the close grace, old-socket isolation after a
new start, late CONNECTING-socket close without touching the new capture, and
normal stop.

Cleanup also cannot be skipped by task cancellation. In Python 3.11+
`asyncio.CancelledError` is a `BaseException`, not an `Exception`, so awaiting
a cancelled `writer_task`/`audio_task` (or a cancelled upstream reader) with
only `except Exception` escaped the `finally` before the final writes. Those
waits, and each cleanup step, catch `(asyncio.CancelledError, Exception)`, so
`db_update_transcription(..., "paused")`, `LIVE_GATE.end_recording()`, the
`live_gate_released` announcement, the `recording stopped` log line
(`audioBlocks=`) and `websocket.close()` always run. `StopCleanupTests` drives
the shipping route with a fake socket/upstream and pins both regressions
(writer/watchdog cancellation and `wait_tail=False`) by mutation.

### The gate closes on audio, so the buttons must ask rather than assume

That pause sequence has a consequence the UI had to learn: **the server keeps the
audio gate closed for seconds after the browser thinks it is paused.** The pause
acks only once the tail is stored, and the stop path's `finally` now flushes the
tail (up to `_LIVE_TAIL_DRAIN_SECONDS`) and joins the writer (5 s), so
`LIVE_GATE.is_recording()` is still true while the pane already says "Paused" —
and both note routes answer `409` for that whole window.
Reported as a pair of 409s on `/summarize` and `/reprocess` from clicks in it.

The browser's `liveRecording` / `livePaused` are a guess made a second early;
`liveGatePending` is the server's answer, and only the server can give it:

- it is set when a pause is requested and when a stop arrives, and cleared by
  the `paused` ack (sent after `end_recording`), by the `live_gate_released`
  SSE push, or by the initial `live_gate_state` SSE message sent when
  `/api/events` connects; there is no `/status` polling;
- in default mode (`MEM_LIVE_BACKGROUND_SUMMARIZE=0`), `renderLiveControls`
  disables Update / Rebuild / Delete on it and the state line says "Finishing
  the last seconds…", so the click that produced the 409 is not offered in the
  first place. In background mode only Delete is disabled by `liveGatePending`;
  Update and Rebuild are gated by the recording/busy checks instead;
- a 409 that still arrives is **a wait, not an error**: `summarizeLive` and
  `rebuildLiveNote` set the flag, await the gate and ask the user to press again.
  The race is transient and self-clearing, which is what separates it from the
  failures a toast is for.

**The 409 text had to change too.** `assert_idle` said "Pause the microphone
before updating notes", which is what a user who just paused has already done —
a refusal that accuses the reader of the thing they did sends them hunting a bug
that is not there. It now allows for the finishing tail and names the remedy
("give it a moment and try again"), and both routes raise it through
`_conflict(exc)` so the reason reaches the log rather than being formatted into a
detail and discarded (the `_service_unavailable` rule, one status code over).
`LiveGateRaceTests` covers the message, the `_conflict` call sites, and the four
client properties above; each was mutation-checked by reverting it.

### The note is about the topic, and a reference is not a mention

Two complaints, one prompt. *"The notes should ignore non-relevant ramblings,
the note should be about the topic"* and *"Only the note-relevant links should be
created, not links to the entire project scope."*

The focus half was self-inflicted: the prompt said **"incorporate every new
section"**, which is an instruction to keep the rambling. It now says what a note
is for — the meeting's topic, i.e. the client and project in the header — what
belongs to it (decisions, requirements, names, roles, owners, numbers, dates,
risks, open questions) and what does not (small talk, side conversations,
unrelated work, speech that adds nothing), and `Summarise; do not transcribe`.
"Return the note unchanged" when a section adds nothing stays, and is what makes
the silence legitimate rather than a model that gave up.

**The note records spoken thoughts, not only action items.** The prompt defines
a live note as the thoughts, concepts, topics and ideas spoken out loud — a
structured map of what was discussed and the ideas derived, not a transcript
and not only a task list. For a podcast/talk it summarises the topics discussed
and the ideas, claims, examples, arguments and conclusions the speakers derive;
action items are derived only when the recording contains them. Each major
theme gets its own `## ` section named for the theme itself (never a bare
`Why`/`What`/`How` heading), ordered top-down from general to specific, with
labeled **Why:** / **What:** / **How:** fields inside each theme (why it
matters or came up; what was said or proposed; how it works or what follows),
omitting an empty level rather than inventing content. Scoped client/project sessions keep the focus rules above.

**No client/project scope is its own mode.** A recording without a client and
project (podcast, talk, interview, personal note) gets an explicit
`Scope: general recording (no client or project identified)` header line and a
concise, tool-free `GENERAL_NOTE_SYSTEM_PROMPT` (the scoped meeting prompt's
fact-linking/tool machinery stays for client/project sessions). It tells the
model not to filter by client/project or discard substantive discussion as
unrelated work: cover every distinct topic, claim, example and conclusion from
start to finish, include claims/explanations/examples (not only action items),
avoid repeating garbled ASR words as note bullets, avoid guessing meanings,
return the complete updated note on every pass (never only the new section),
and never repeat the title or a heading. When the blocks fit the doubled
window budget the general note is made in one call, avoiding multi-window
incremental rewrite drift.

The link half had two causes, and the code one mattered as much as the prose:

- **`referencedFactIds` was unioned into the note's existing references.** That
  made every early over-link permanent: the list could only grow, so a note that
  once cited its project scope could never be corrected, and the union was
  invisible in the prompt — the model had no way to prune. It **replaces** the
  list now, the prompt says so ("keep the ones that still apply and drop the ones
  that no longer do"), `BLOCK_REFERENCES` reads *"FACTS THIS NOTE REFERENCES
  TODAY (return the ones to keep)"*, and an answer that **omits** the key keeps
  what is there — "unchanged" is a legitimate answer and must not unlink
  everything. An explicit `[]` clears it.
- **The candidate list is the whole client scope**, and a small model reads a
  list in front of it as a checklist. The prompt says the list is *context
  rather than a checklist*: do not cite a fact merely because it belongs to the
  same client or project, and do not cite the whole list.
- **"Most sections need no reference at all" over-corrected to *no references
  at all*.** That sentence produced a note on the HAL context layer with
  `referencedFactIds: []`, so the fact carried its metadata (`source:
  live_notes`, `transcriptionId`, `segmentIds`) and **no `REFERENCES` edge** —
  reported as "the live transcriptions are not linked to the corresponding
  facts, only the metadata is added". The discouragement is now paired with the
  affirmative rule — reference a fact whenever the note discusses or depends on
  that record, and a note that keeps naming a listed record should link it.
- **`note_reference_fallback` is the deterministic floor under the model's
  choice.** When the answer carries no ids at all, any candidate whose **whole
  title** appears in the note text (case-insensitive) is linked, up to
  `MEM_LIVE_REFERENCE_LIMIT`, longer titles first. A record the note names
  verbatim is one the note is about and no inference is involved; a title under
  `NOTE_REFERENCE_MIN_TITLE` (3 chars) is a word rather than a name, so "AI" or
  "Status" cannot link a record the note never mentioned. The model's answer is
  respected when it *does* answer — the fallback only runs on an empty list.
  `NoteReferenceFallbackTests` calls it; `JobContractTests` pins that it runs
  before `_commit_note_window`, because the note is written by
  `db_set_note_references` and a fallback after the commit would leave the
  reported symptom in place.
- **An empty candidate list is logged at WARNING**, because that is the one
  thing that makes "the note has no links" undiagnosable: a session with no
  client scope, or a client with no facts, gives the model nothing to choose
  from.

`MEM_LIVE_REFERENCE_LIMIT` (default 12) is the **backstop, not a target**: more
than a dozen citations is a note describing the project rather than the meeting.
`MEM_LIVE_FACT_LIMIT` (100) still bounds how many candidate titles are offered,
and the ranking by overlap with the current window happens *before* that cap — so
lowering it is the knob to reach for if the model still over-links.

`PromptTests` pins the sentences (a prompt is text; nothing else notices when one
changes) and `ParseNoteTests` pins replace-vs-omit-vs-empty and the cap. Three
mutations bit: restoring the union fails three tests, dropping the cap fails the
count test, and softening "not a checklist" fails the prompt test.

**Relevance at the topic is not relevance at the sentence, and the input is
speech recognition.** A note came back with its own numbers stated three times
and closing on *"Dan Pyre is identified as suspectable, indicating potential
issues with the process"* — a misheard name and a nonsense word presented as a
finding. Two instructions were missing, and neither is a duplicate of "leave out
small talk":

- Every sentence must carry something a reader would act on (a decision,
  requirement, number, date, owner, risk or open question), a sentence that only
  restates another is deleted, and hedged commentary about speech the model could
  not follow is forbidden. That last one is what turned an unintelligible phrase
  into an apparent conclusion.
- The model is told the text is **machine speech recognition**: no reliable
  punctuation, repetitions, and misheard proper nouns, numbers and abbreviations.
  It is explicitly **allowed** to read a garbled phrase as the thing it sounds
  like — preferring a spelling that appears in the header or the candidate list
  over a homophone — and the permission is bounded in the same paragraph
  ("correcting a misheard word is not inventing a fact", and an unresolvable
  passage is left out). A licence without that bound is a licence to invent, and
  the pre-existing "never invent" sentence would then contradict it.

A note job is per-user serialised with its own `asyncio.Lock`, **not**
`claim_maintenance`. Maintenance locks the vault for a reclassify or restore;
holding one for the length of a meeting would block both and has nothing to do
with the microphone.

### A rewrite that repeats itself is a decoder failure, not a prompt failure

`granite3.3:2b` answered a note update with `{"error":"prediction aborted, token
repeat limit reached"}` — HTTP 500, and the job died with it: *"Ollama returned
HTTP 500 ..."* in the log and no note at all. That message is Ollama's own guard
stopping a prediction that degenerated into the same token run, and a greedy
decode is what invites it. **No call site pins a temperature any more**:
`get_llm_response` inherits the model's recommended sampling (GGUF
`general.sampling.*` via Ollama, `default_generation_settings` on Strata) and
falls back to greedy `temperature: 0.0` only for a model whose card recommends
nothing (`granite3.3:2b`). Rewriting a long Markdown document is still the
shape that loops when the decode is greedy: it re-emits a heading or a bullet
until the guard fires.

The same call then failed a second way, and it is the same diagnosis one step
further: `content:"" done_reason:"stop" eval_count:1` after **85 s** of prompt
evaluation (`prompt_eval_count=2449`). The model loaded, read the prompt and
emitted a single token. At temperature 0 that is a fixed point — the identical
request produces the identical nothing — so patience is not the remedy and only
different sampling is.

**Those numbers are the diagnosis, and "memory pressure" was the wrong reading.**
The report came from a **Rebuild note with every model unloaded**, so nothing was
competing for the card: 2449 tokens in 85 s is ~29 tok/s, which is **CPU
inference**, the documented consequence of a deploy that dropped the GPU
reservation. `_ollama_timing()` now renders Ollama's own nanosecond
fields into the empty-answer ERROR line — `prompt=2449 tok in 85.1s (29 tok/s),
answer=1 tok, load=2.7s, done_reason=stop` — and appends the GPU check only when
the rate is under 100 tok/s, because a *fast* empty answer is a different fault
and must not send every operator to the deploy.

Three parts, and none of them replaces the others:

- **`get_llm_response` takes an `options` dict** merged over the model's
  recommended sampling (or the greedy `temperature: 0.0` fallback when the
  model advertises none), caller keys winning — including temperature, or a
  retry would be the same decode again. Every other caller is unchanged.
- **`LIVE_SAMPLING` sends `repeat_penalty: 1.15` / `repeat_last_n: 256`** and
  leaves temperature to the model's recommended settings, so the normal path
  follows the model card and the penalty only breaks a run the decoder is
  looping on. `LIVE_SAMPLING_RETRY` is *stronger and narrower* — penalty 1.4
  over 64 tokens, temperature 0.35, `top_p: 0.9` — because a retry at the same
  settings is not a retry.
- **Exactly one retry, and only for these degenerate outcomes.** `if attempt
  or not is_repeat_abort(exc): raise` handles the abort, `if attempt: break`
  handles a second empty answer, and everything else (timeout, missing model,
  HTTP error) propagates on the first attempt because being asked twice does not
  improve it. `is_repeat_abort()` lives in `live_notes.py` (stdlib, callable by
  the suite) because the remedy is unique — waiting does nothing.
- **`parse` runs *inside* the retry loop, and that placement is the fix.** A
  third degenerate outcome is a **non-empty, unusable** answer: production got 62
  tokens of word salad — `"Pro Ad / Access / At S An Ac A U Ar Under Of …"` — for
  a JSON rewrite, `done_reason: "stop"`, `eval_count: 62`. Parsing *after* the
  call turned that into a dead end while an empty answer got a second attempt,
  which is the same fault treated two ways. `_call_live_llm(..., parse=…)` now
  hands the answer to a callable and retries a `LiveNoteError` once.
  **`LiveNoteTooLong` is re-raised first and never retried**: it is a good answer
  to a different problem (the caller compacts it), and retrying asks the same
  model for the same length again. The handler order is load-bearing for exactly
  the reason the merge-draft `MergeDraftTooLarge` order is.
  That word-salad answer is also the evidence that `granite3.3:2b` is the wrong
  model for this one call: it is excellent at extraction from short prompts and
  loses the thread on a 2.4k-token Markdown rewrite, so `MEM_LARGE_MODEL` (which
  defaults to `MEM_TINY_MODEL`) is the knob to move — `nemotron-3-nano:4b` is
  already the judgement model here and is a drop-in.

After the second failure the job raises `LiveNoteError` naming `MEM_LARGE_MODEL`
and telling the operator to look at the timing lines above: a prompt rate in the
tens of tok/s is CPU inference (`docker exec ollama ollama ps` must say
`100% GPU`), and "Ollama returned HTTP 500" tells the reader none of that.
Nothing is consumed on a failed window, so the segments are still there for the
next pause or **Rebuild note**.

`NoteCallRetryTests` **drives** `_call_live_llm` against a scripted
`get_llm_response` — empty-then-good retries with the retry set, whitespace-only
counts as empty, one abort retries, **garbage retries and `LiveNoteTooLong` does
not**, and the call **count** is asserted for a timeout and a missing model,
because "it raised" looks identical whether it was retried or not. The scripted
fake raises a named `AssertionError` when its replies are exhausted, so a
mutation that removes the retry reports "the retry never happened" instead of an
`IndexError` from the harness. `RepeatAbortTests` calls the predicate and pins the
two sampling sets as a pair; `EmptyAnswerTimingTests` in `test_llm_reliability`
calls `_ollama_timing` with the production numbers, drives the logged ERROR line,
and asserts a GPU-speed prompt evaluation is **not** blamed on the CPU. Mutations
that bit: `if True: raise`, `if True: break` on the empty answer, a retry set
equal to the first, a retry temperature of 0.0, `pass` instead of `raise` for
`LiveNoteTooLong`, and dropping the retry from the parse branch.


### The panel is pushed to; there is no status polling

The Live panel originally polled `/api/live/transcriptions/{id}/status` every
1.5 s while a job ran, and fell back to polling from `settleLiveGate` when the
push path was down. Both request loops are gone: the panel now reads all live
status as async SSE messages on `/api/events`.

What is published, and by the layer that knows the fact:

- **`live_note_job`** from `_announce()`, called at the end of `_set_job` and
  once in `start_note_job` before the task starts. It carries `_job_public()`, so
  the browser gets the same snapshot the old status endpoint returned.
  `_announce` is fire-and-forget on purpose: `publish_db_event` awaits a put per
  subscriber, and a browser that stopped reading must not hold the coroutine
  that owns the commit. It returns silently when there is no running loop.
- **`memory_changed`** from `_commit_note_window`, after the write and after the
  consumption markers (`action: add|update`). A note is an ordinary fact, so
  every other fact consumer must hear about it too.
- **`live_note_updated`** from `_commit_note_window`, after the note,
  references and consumption markers are written and after `memory_changed`.
  It carries the committed snapshot (`transcriptionId`, `note` with `id`,
  `name`, `text` and title-only `references`, and consumed `segmentIds`) so
  the Live panel can replace the visible note after a pause-triggered or paused
  manual note job commits. The publish is guarded (`try/except` logs a WARNING)
  because the commit has already succeeded; a browser that disconnected must not
  turn a written note into a failed job.
- **`live_transcript_updated`** from the transcript commit (or a segment
  invalidation), carrying `{transcriptionId, transcript:{text, revision,
  updatedAt, throughSeq}, reconstructedSegmentIds}`. Block metadata stays
  internal; the ids tell the dashboard which raw rows are now processed. The
  publish is guarded like the note snapshot.
- **`live_transcript_job`** from `_publish_transcript_job_event`, carrying the
  public transcript job snapshot
  `{transcriptionId, status, phase, revision, error, startedAt, finishedAt}`.
- **`live_segment_added`** and **`live_segment_updated`** from the WebSocket
  proxy's single writer. ASR slices arriving within
  `LIVE_SEGMENT_SEPARATION_SEC` (1s) of the open segment's `endSec` are
  appended into the same persisted `:TranscriptionSegment` (same id/seq,
  extended text and `endSec`, `reconstructedRevision = 0`) and announced as
  `live_segment_updated`; a gap >=1s starts a new row announced as
  `live_segment_added`. Both carry `{transcriptionId, segment}` where `segment`
  includes `reconstructed` (`reconstructedRevision > 0`). The dashboard
  upserts/dedupes/sorts raw segments, so every tab sees the same persisted row
  updated as slices arrive instead of browser-local `live-tmp-*` placeholders.
  The browser WebSocket still forwards the ASR transcript message for protocol
  compatibility, but segment rendering is driven by SSE.
  Both transcript events are user-scoped on the same event bus.
- **`live_transcriptions_changed`** from transcription creation, status
  transitions and REST update/delete, carrying
  `{action: create|update|delete, transcriptionId}` after the write succeeds.
  Every signed-in tab hears that the sidebar/detail changed and reloads the
  list through `loadLive({force:true})`.
- **`live_gate_released`** from `_announce_gate_release()` in `gui.py`, after
  every `LIVE_GATE.end_recording`.
- **`live_gate_state`** once at the start of `/api/events`, carrying
  `{"recording": LIVE_GATE.is_recording(user_id)}`. A reconnecting tab that
  missed a `live_gate_released` event learns the current gate state without
  asking the server over HTTP.

Client side: `initSSE` registers `live_note_job`, `live_note_updated`,
`live_transcript_updated`, `live_transcript_job`, `live_segment_added`,
`live_transcriptions_changed`, `live_gate_released`, `live_gate_state` and
`memory_changed`. `onLiveNoteUpdated(data)` ignores events
for other transcriptions, replaces `liveDetail.note` (including an empty
`references` default) plus the transcription's `noteId`/`noteTitle`, and
re-renders the note and session row in place. Transcript SSE handlers ignore
events for another transcription and require a newer revision than the visible
snapshot; they update `liveDetail.transcript`/`transcriptJob`, the primary
reconstructed pane and the subtle transcript state line (`Reconstructing
speech…`, `error`/`deferred` with its error text). A `live_note_updated` or
`live_transcript_updated` must never re-introduce `/status` polling, and
`live_note_job`/`live_transcript_job`/terminal detail refresh still updates the
full detail.
`scheduleLivePoll` just clears the old
timer and never calls `/status`; `settleLiveGate` resolves from
`liveGateReleased`, the waiter woken by a push, or times out cleanly when the
stream is down (a later 409 re-arms it; the default wait is 1.5 s, while the
stop path passes a 40 s tail-sized timeout). On SSE `onopen`, if the active panel
still has a job marked running, the client refreshes the transcription detail
once (the normal detail read, not `/status`) so a terminal event missed during
disconnect is recovered. `onerror` only leaves EventSource to reconnect; it
does not start a poll.

**Raw slices update the open segment and the transcript pane shows progress.**
The writer updates the open raw segment as each ASR slice arrives and publishes
`live_segment_updated`; the old reconstructed block stays in the processed
transcript while `db_invalidate_transcript_segments(..., keep_blocks=True)`
reopens its raw sources and clears note consumption. A processed segment
carries `reconstructedSourceText` (the raw snapshot the LLM saw); live ASR
slices grow `seg.text` and the segment API exposes only the added suffix as
`pendingText`, so the primary transcript pane appends just that suffix in
light gray (`.live-pending-raw`) inline at the end of the processed text
instead of graying the whole segment or adding a separate gray segment block. Once
reconstruction commits, the new block replaces the old text and
`reconstructedSegmentIds` marks the raw row processed. If a segment grows while
the model is answering, the pass still commits the block for the snapshot it
processed: the new block replaces the old text, `reconstructedSourceText`
records that snapshot, and the segment's `reconstructedRevision` stays 0 so
the newer raw suffix remains pending/gray for the next pass. Progressive
processing therefore never halts waiting for the open segment to become
stable, and a changed segment is never stamped as fully processed. While
`MEM_LIVE_BACKGROUND_SUMMARIZE=1`, a per-recording ticker also marks the open
segment dirty at least every `LIVE_LLM_MAX_INTERVAL_SEC` (10s), even if no new
slice arrived, and calls `notify_live_segments_stored` so reconstruction runs
at least that often while the segment is still open.

**Live-stream ownership is per browser session.** The server session id (the
HttpOnly cookie) is the opaque owner token, so two browsers signed in to the
same account have different tokens while tabs of one browser share one. When a
WebSocket recording opens, `LIVE_GATE.claim_live_stream(user_id, transcription_id, owner)`
reserves the account's one live stream; the claim survives a **pause** because
the owner browser still has its socket open and can resume/stop it, and is
released in the socket's `finally` (or on shutdown). A second browser opening
the socket gets 4502 (paused or active) and cannot start/resume another
recording. REST delete/update and segment edit/delete guards also refuse a
transcription whose live claim belongs to another session. List and detail rows
carry `liveActive` (this transcription has an open stream) and
`controlledElsewhere` (that stream belongs to another browser session); the
dashboard disables Start/Pause/Resume/Stop/Delete, locks the scope/language
selectors, hides segment edit/delete actions, and shows a view-only state line
whenever the recording is controlled elsewhere. The recording gate still
releases on pause for note jobs; only the live-stream claim persists until the
socket closes.

**The gate release is remembered, because the push arrives before the waiter
exists.** The server ends the gate and publishes `live_gate_released` the moment
the socket closes, while the browser's own `stopped` handler only asks 1.8 s
later (`onLiveCaptureStopped` waits for the server's segment writer).
`liveGateReleased` keeps `{id, at}`, so a waiter that arrives afterwards settles
at once, and it is cleared when a pause or stop is asked for or after a Start
passes its no-key guard (a failed Start leaves it intact).

**The stop refresh must wait for the release and read again after it.** The
1.8 s first read can still catch the row as `recording` while the tail drains;
the stop path therefore awaits `live_gate_released` with
`LIVE_STOP_GATE_WAIT_MS` (40 s; `settleLiveGate` keeps its 1.5 s default for
other callers), then re-fetches both the detail and the sidebar list so the pane
and row show `Paused` with the final segments instead of lingering on the stale
Recording snapshot. It stays SSE-driven (zero `/status` calls). A
`liveStopRefreshToken`, the active transcription id and the selection state
invalidate stale timers and awaits when a recording is switched, stopped again
or restarted. Only an explicit selection/open advances `liveSelectionToken` and
holds `livePendingSelection`; automatic opens (`loadLive`'s internal detail read,
SSE/job resyncs and stop refresh) carry `background: true` and
`liveAutoOpenToken`, skip while a pending selection exists, and cannot
invalidate a newer explicit selection. `openLiveTranscription` checks the
selection token (and background token/pending state plus `staleIf`) after
`api.get` before mutating state. `loadLive` accepts `staleIf`, abandons a stale
list/sidebar update after its fetch, and forwards the guard to its internal
background detail open. The stop refresh captures the selection token and passes
`stopIsStale` to both its detail opens and both `loadLive` calls, so a response
landing after a switch or a same-id new recording cycle is ignored while a
normal stop still refreshes the sidebar and detail to `paused`. A failed Start
with no ASR key leaves the pending stop refresh timer and remembered
`liveGateReleased` intact: `liveGateReleased = null` and
`cancelLiveStopRefresh()` run only after the no-start guards pass.
`LivePanelPushTests` drives a release arriving at 3.5 s with fake timers and
asserts the post-release detail/list reads, `Paused · 9 segments`, and the final
tail segment; a user selection or same-id new recording started while the stop
refresh's list fetch is in flight asserts the newer state wins and the sidebar
converges; a missing-key Start case asserts the pending timer and remembered
release survive. Reverting the waiter, post-release refresh, stale guard,
`loadLive` propagation or guard ordering fails those tests.

`onLiveJobEvent` and `onLiveGateReleased` guard their `renderLiveControls` call
on an open transcription: an event can arrive before a pane is showing one, and
`renderLiveControls(null)` reads the record to label the state. The node harness
caught that as a thrown `null.segmentCount`, which is exactly the class of defect
it exists for.

**`LiveCapture.stop()` only announces a capture it believed was active, so Stop
could do nothing at all.** `stop()` ends with
`if (!silent && wasActive) this._emit('stopped', …)`, and `liveRecording` is
only cleared by the `stopped`/`closed` handlers. A Stop pressed while `start()`
was still waiting on `getUserMedia` or the socket (`liveRecording` is set
**before** `LiveCapture.start()` is awaited) therefore cleared nothing, left the
button enabled and left the pane saying Recording — reported as *"recording seems
to be on, but stop is not working"*. Two fixes, and both are needed:
`stopLiveRecording` calls `onLiveCaptureStopped` itself when the flag is still
set after `stop()` returns, and `liveStartToken` makes the click beat the start
that is still in flight — otherwise the pending `start()` lands, sets
`active = true`, and puts the panel back into Recording. `LivePanelPushTests`
drives the first one through the fake DOM with `LiveCapture.active = false`.
(The `Uncaught (in promise) Error: Could not establish connection. Receiving end
does not exist.` reported alongside it is Chrome extension messaging —
`chrome.runtime.sendMessage` with no listener, called from a script an extension
injected into the page's **main world**, which is why DevTools attributes it to
`gui:1`. The string appears in no file in this repository and the dashboard uses
no `chrome.*` API. `isExtensionMessagingError()` is the predicate behind an
`unhandledrejection` listener that downgrades exactly that message to a labelled
`console.warn`, because an "Uncaught (in promise)" line makes the console look
like the app is broken; every other rejection still surfaces. To confirm the
source, load `/gui` in a private window with extensions disabled — the line
disappears. `LivePanelPushTests` calls the predicate in both directions.)

`LiveJobEventTests` **calls** `_announce` against a recording bus (payload
fields, `user_id`, event name) and pins the two call sites a behavioural test
cannot see; `LivePanelPushTests` drives the handlers through the fake DOM — a
gate event must clear `liveGatePending` *and* wake a waiter, and another
recording's event must be ignored. It also **paces** the late-waiter case: a
remembered release must settle `settleLiveGate` in under a second, and with
`sseOpen()` true and no push at all it must make zero `/status` calls. That
second one counts only URLs containing `/status`, because the harness's own
app init fetches `memories` through the same `api.get` and a plain counter
reported a poll that never happened. Both mutations bit: removing `_announce`
from `_set_job`, and removing the `sseOpen()` guard. A third stop-late
case drives `onLiveCaptureStopped` with fake timers: the gate release lands
after the old 1.5s wait would have expired, and the test asserts the wait is
aligned to the stop budget and that detail and sidebar are re-fetched after
the release so the label renders `Paused · N segments` with the final tail
segment instead of the stale `Recording` state (still zero `/status` calls).

**A live turn is not a sentence, so the transcript block is joined before the
model reads it.** asr-mcp ends a turn on 320 ms of sub-threshold audio, not on
punctuation, so one spoken sentence arrives as three segments and each one
carries no full stop. `format_segments` used to render one line per segment
(`[00:01] Speaker 1: over 300`), which reads like captions — and the note
inherited it: run-on sentences, a number restated three times, and no sentence
boundary to hang a decision on. `segment_paragraphs()` groups consecutive
same-speaker turns into one line, with the timestamp and the speaker name once
per run, and closes each piece properly: whitespace collapsed, an unterminated
turn given a full stop after stripping a trailing `,;:—–-` (so `over 300,` does
not become `300,.`), trailing quotes and brackets stepped over when deciding
(`he said "yes."` must not become `yes.".'`), an already-terminated turn left
alone, and the first letter capitalised unless it is a digit. A blank turn is
skipped rather than splitting the run, because an `empty` turn is silence and a
pause is not a change of speaker.

This is a **rendering, not a rewrite**: the rows, their ids and their
`consumedBy` markers are untouched, so "delete a summarised segment" still means
what it says. The Live pane applies the same rule — a continuation turn drops
its repeated speaker label and time (the time cell stays, empty, so the text
column does not shift) — and each segment keeps its own ✏️ / 🗑 so editing a
fragment still addresses one row. `ParagraphTests` calls both functions for the
join, the per-run timestamp, the `,.` cleanup, the quote case, the empty turn and
the capitalisation, and asserts `build_live_prompt` shows one line per run;
re-injecting the per-segment render fails four of them.

### The prompt is four blocks (five for a correction) and the output is validated

`build_live_prompt` emits exactly: the existing note (title + markdown), the
unconsumed reconstructed blocks (adapted into note segments by
`blocks_to_note_segments`, carrying their raw source ids), the titles this note
already references, and the candidate titles it may reference. When a raw
segment edit or deletion reopened noted speech, an extra `REMOVED OR EDITED
SPEECH` block is inserted between the note and the new transcript, carrying the
superseded block snapshot so the model can remove a deleted section or rewrite
an edited one; `format_superseded_segments` labels each passage `REMOVED` or
`EDITED`. **Fact bodies are never sent** — the note is supposed to be the
user's summary, not a second copy of the vault.

Candidates are scoped to the transcription's **primary client**: `FOR_CLIENT`
edges to that client, plus `IN_CONTEXT` edges to the selected project. They
never include `RELEVANT_TO` records, `Notes`, or the note itself. Ranking by
title overlap happens **before** `MEM_LIVE_FACT_LIMIT` is applied; ranking after
the cap would only reorder whatever the graph returned first. Already-referenced
facts are always offered again so the model can keep or drop them.

The model returns `{title, text, referencedFactIds}`. `parse_note_json` strips
prose and fences, requires non-empty text, drops ids outside the allowed set,
unions the note's existing references, and refuses an over-long note with
`LiveNoteTooLong` rather than slicing it. An over-long answer gets one
compaction pass driven by `build_compaction_prompt` with a numeric target (70%
of `MEM_LIVE_NOTE_MAX_CHARS`); if it is still too long the window fails and
nothing is consumed.

`num_predict` is `live_output_budget(prompt_chars)` — the context window minus
the estimated prompt — with `MEM_LIVE_MIN_NUM_PREDICT` as a **refusal floor**,
not a fixed budget. A selection below the floor is refused with a 400 naming the
segment count and the estimate; the request is not attempted.

Live calls send no `num_ctx`: the serving server owns the context window per
model. `MEM_LIVE_CONTEXT_TOKENS` is the planning estimate the budget is computed
against (keep it at or below the server's window), not a request parameter. The
note endpoint was verified to accept tools and the JSON response format together
(probe: HTTP 200 with a valid JSON answer), so the format is always passed
rather than gated on whether tools are in use.

### A prompt is not a guard: the note's shape is checked

`LIVE_SYSTEM_PROMPT` used to say *"Structure the note into multiple paragraphs
representing separate thoughts"*, and production returned a note whose `text`
was **1023 characters with no newline in it at all**. `renderLiveNote` hands
`note.text` to `marked.parse`, which rendered it correctly as exactly one `<p>`
— so the complaint "I don't see the structure of the live notes" was a content
defect, not a rendering one. Two things conspired, and both are worth keeping:
the session had **no pause boundary and a single speaker**, so `format_segments`
produced one 7k-char line and the prompt's only structural cue (a blank line is
a pause) never appeared; and "multiple paragraphs" is an adjective a small model
can satisfy in its own way, so it wrote a summary.

- **The prompt now states a format, not a preference.** A `## ` heading per
  topic, one paragraph per thought, blank line between paragraphs, and the
  sentence *"A note that is a single paragraph is not a note"*.
  `PromptTests` pins those words, because a prompt is text and nothing else in
  the suite notices when a sentence changes.
- **`note_structure_problem(text)` decides whether the answer has structure**,
  and the answer is checked rather than assumed. It splits on blank lines,
  ignores headings when counting blocks, and only complains when the single
  block is longer than `NOTE_SINGLE_BLOCK_CHARS` (400) — two sentences have
  nothing to split, and forcing a break into them would be editorial rather
  than structural.
- **`_reformat_note` is one repair call for an unstructured answer**, driven by
  `build_structure_prompt` (the note alone, never the transcript) and
  `STRUCTURE_SYSTEM_PROMPT`, which says *"This is a formatting pass, not a
  summary. Keep every sentence, name, number, date, owner and decision"*. Sending
  the transcript again makes the model rewrite the content instead of its
  paragraphs, and the pass is cheap precisely because it receives one note.
- **A repair that does not take keeps the original.** An over-long repair, a
  parse failure, a content-dropping answer (less than 85% of the original
  content tokens kept — the small live model was producing a clean but much
  shorter note here) and an answer that is still one block all return the note
  unchanged and log a WARNING. A wall of text is still worth reading; a rewrite
  this pass cannot verify kept every decision is not. `NoteStructureRepairTests`
  drives the function against each of those cases, and `JobContractTests` pins
  the call site — check, then repair, then commit — because a helper tested in
  isolation is not a test of its call site, and repairing after the write would
  fix a note the reader already has.
- **The answer shape is stated, and an empty note is refused by name.** Two
  failures came out of one first window: at temperature 0 the model answered
  `"text": ""`, because *"If a new section adds nothing, return the note
  unchanged"* is satisfied by returning the empty note it was given; and on the
  retry at temperature 0.35 it answered `"text": [{"paragraphs": []}]`, because
  "one paragraph per thought" invited a paragraph *structure* for a field that
  has to be one string. The prompt now says **"An empty note is never the
  answer"** and spells the JSON out — `title` and `text` are strings, `text` is
  one string, never a list, never one entry per paragraph — and `PromptTests`
  pins both sentences. `parse_note_json` already refused a non-string `text`
  with the same "no note text" reason, and `ParseNoteTests` now pins that too,
  so the shape the retry produced cannot be stored as a note.

A long pause is split by `segment_windows` and processed **sequentially**, so
each window sees the note the previous one produced. Consumption markers are
written only after a successful commit, so a failure, a timeout or a recording
start leaves the same segments eligible for the next attempt.

### A pause is a thought, and the tools exist because the prompt is a snapshot

`segment` rows carry a `boundary` flag, written by the WebSocket proxy through
`db_set_segment_boundary` when the user pauses and once more when the stream
stops. It is stored rather than derived, and that is not a preference: asr-mcp
restarts its clock on every connection, so a gap in `startSec` is an artefact of
reconnecting. A heuristic over timestamps would therefore put a thought boundary
wherever the network hiccupped and none where the speaker actually stopped.

Three readers, and they must agree:

- `segment_windows` closes a window on a boundary as well as on the character
  budget. The budget is a transport limit (`LIVE_WINDOW`, the model's context);
  the pause is the unit the note is *written* in. Windows cut purely on
  characters merged unrelated thoughts and split one argument in half, which is
  what "a wall of short text" described.
- `segment_paragraphs` / `_paragraph_runs` end a speaker run at a boundary even
  when the speaker has not changed — a person resuming the same point after a
  pause has started a new paragraph — and `format_segments` renders that as a
  blank line, the only way a pause survives into the prompt. `segment_paragraphs`
  stays a three-tuple: the fourth element (`closed`) is only for the renderer.
- `LIVE_SYSTEM_PROMPT` says a blank line is a pause and one paragraph is one
  thought, in both directions: do not split one argument, do not merge two.

**The note model now has a real tool channel**, which it did not have before:
`/api/chat` accepts `tools`, but nothing sent any and nothing read `tool_calls`,
so a model answering with a call got its own request retried as an unusable
answer — the capability was assumed, never present.

- `common.get_llm_response` grew `tools=`, `history=` and `return_message=`.
  `history` is used *instead of* rebuilding system+user, because the tool loop
  holds the assistant turn that carries the call and a rebuilt message list
  drops it. `return_message` returns `{role, content, tool_calls}`; every other
  caller still gets a string and never learns the channel exists. An empty
  `content` with tool calls present is **not** the empty-answer ERROR — asking
  for a tool is a successful answer.
- **The call itself is an `LLMCall`** (`core/llm_harness.py`, documented in
  `docs/llm-harness.md`): the harness owns the message list, the tool loop and
  the per-conversation log id, while `_call_live_llm` keeps the live-note
  specifics - the priority-gate cancel hook registered per call and cleared in
  `finally`, the retry policy, and the prompt rebuild.
- `LIVE_TOOLS` (schemas) is in `live_notes.py`, which stays stdlib-only;
  the executors are in `live_pipeline._refresh_note`. Four tools:
  `lookup_fact` (the prompt carries titles only, so this is the one read that
  puts a body in front of the model, scoped to ids it was already offered and to
  the caller's own vault), `get_note_block`, `replace_note_block`,
  `append_note_block`.
- **The note is shown with `[1]`, `[2]` paragraph numbers, and the numbering is
  a tool address, not content.** `strip_block_markers` removes it in
  `parse_note_json`, because a model that echoes the marker back would store it.
- **The prompt is rebuilt after every tool round** (`refresh_prompt`): a
  `replace_note_block` shifts the numbering, so answering against the previous
  prompt would put the model's next edit on the wrong paragraph. The rebuilt
  prompt is appended as a new user message - the harness never rewrites the
  prefix - and it says it supersedes the earlier prompt.
- `MEM_LIVE_TOOL_ROUNDS` (3) caps the loop, passed to `LLMCall` as
  `max_rounds`. Each round is a full prompt evaluation on a card ASR shares,
  and a small model will otherwise ask for another lookup indefinitely.
- **A tool failure is reported to the model, not raised.** The note still has to
  be written; `LLMCall` is constructed with
  `raise_tool_errors=(NoteJobDeferred, LiveNoteError)`, so only those escape,
  because they mean the job is over rather than that one lookup went wrong.
- **Earlier turns are revisions, and the newest `EXISTING NOTE` is
  authoritative.** `LIVE_SYSTEM_PROMPT` states that prior user/assistant turns
  in a continuation conversation are earlier revisions of the same live note:
  update from the newest transcript and do not restore a paragraph or reference
  the newest `EXISTING NOTE` no longer contains. The newest user message is the
  only source of truth for the note; history is context, not state.
- **A tool refresh is appended, never substituted.** `LLMCall.run` appends the
  assistant turn that carries the tool calls, one `tool` message per result,
  then the rebuilt prompt as a new user message, so the request prefix stays
  byte-identical for the server's KV cache. The seeded prior user/assistant
  turns and the system message are untouched. A retry calls `reset()`, which
  restores the message list from the same `history_seed` after the system
  message and before the new user prompt, discarding failed tool turns and
  keeping the conversation id.
- **The JSON `text` is still the commit; the tool edits are a scratchpad.** The
  one exception is pinned: if a tool edited the note and the model then echoed
  the note it was given *unchanged*, the edited text wins — otherwise the tool
  would be a no-op that reported success.
- **The tool loop itself lives in `LLMCall`** (`_run_tool_call`, `_log_tool`),
  while the `run_tool`, `refresh_prompt` and `parse_answer` closures stay
  **nested inside** the functions `test_live_notes.py` lifts, for the same
  reason `_unload_asr` is. The lift namespace provides `LLMCall`
  (transport-bound in the tests) instead of `_turns`; a lift harness is a
  client of the function's surface, so a new module-level name it reads is a
  new name in the namespace.

`PauseBoundaryTests`, `NoteBlockTests`, `ToolSchemaTests` and the two
`NoteCallRetryTests` tool cases drive all of it; the schema test also asserts the
prompt names every tool, because a tool the prompt does not mention is one the
model will not call.

### Status, rebuilds and restarts

- Statuses are `idle`, `recording`, `paused`, `processing`, `deferred`,
  `error`. `deferred` is the recording-preempted outcome and is not a failure.
- `GET /api/live/transcriptions/{id}` adds
  `transcript: {text, revision, updatedAt, throughSeq}` (empty text/revision 0
  before the first commit; block metadata stays internal) and `transcriptJob`
  (current public transcript job snapshot, or idle). The list/status responses
  keep `backgroundSummarize` for compatibility; `/status` remains available for
  tests/debugging but the dashboard never polls it.
- Jobs live in memory. A restart loses the registry and therefore the status
  (and the continuation history, safely), but **not** the note or the
  consumption markers: the graph is the truth, and `/status` answers `idle` for
  an unknown transcription.
- In background mode continuous **transcript** jobs are ordinary in-memory jobs
  started by the debounced scheduler; each successful window commits
  reconstruction blocks and pushes a `live_transcript_updated` snapshot while
  the job continues to the next window, and the job's `finally` schedules the
  next pass if segments arrived meanwhile. Note commits happen only from the
  pause-triggered pipeline or paused manual actions and push `live_note_updated`.
  Manual update/rebuild and context/scope changes invalidate the note
  continuation history as above.
- Transcript job snapshots expose `queued`, `running`, `done`, `error`,
  `deferred` and idle shapes (`idle` reports the current revision); the
  in-memory registry drops on restart, but committed blocks, revisions and
  dirty markers persist in Neo4j, so the next segment/edit/pause retries dirty
  speech. A failed or cancelled window leaves earlier transcript commits intact
  and its input segments dirty.
- **Update now** calls `POST .../regenerate`: it resets `reconstructedRevision`
  to 0 on every raw segment with text, then schedules the same
  reconstruct-then-note pipeline a pause uses (`schedule_note_pipeline(...,
  "unconsumed")`). The transcript is regenerated from raw evidence before the
  note is updated, so manual transcript edits are replaced (the confirmation
  says so). It refuses while recording is active, and a second press merges into
  the running pipeline's pending pass.
- **Rebuild note** calls `reprocess {mode:"all"}`. It releases the old
  consumption markers, resets `notedRevision` on blocks, drops continuation
  history for the linked transcription, and rewrites the same `Fact` id in
  place, so links, references and search history survive; manual edits are lost,
  which is what the confirmation says. `mode:"unconsumed"` is the pause
  behaviour. An up-to-date rebuild skips the model: when a note with text
  exists and every block is noted (`notedRevision == modifiedRevision > 0`),
  the job comes back with `status: "up_to_date"` and the route answers `200`
  (a started job is `202`); `force: true` in the request body bypasses the
  check, and the dashboard's Rebuild button confirms ("The note is already up
  to date. Rebuild it anyway?") and re-posts with it. The recording refusal and
  the running-job check both run before this one, so a rebuild while recording
  is still `409` even when it would be a no-op, and a second click joins the
  running job instead of skipping it. While dirty segments remain, a paused
  manual action chains reconstruction before the note job; an active transcript
  job answers `409`.
  Every note LLM call — incremental, compaction, re-format and rebuild — uses
  `MEM_LARGE_MODEL` / `MEM_LARGE_LLM_URL`; transcript reconstruction stays on
  `MEM_SMALL_MODEL` / `MEM_SMALL_LLM_URL`.
- **A rebuild is single-pass over size-packed windows.** It packs the blocks by
  size into as few windows as the note budget allows: the window is
  `rebuild_window_chars` (the context minus the minimum answer reserve and the
  rebuild reserve, floored at `MEM_LIVE_WINDOW`), block boundaries are ignored
  because every block already ends on one, and a block is never split. It
  carries no window turns as
  history and clears the continuation history when it starts, so a later
  window cannot inherit an earlier one's conversation. It carries the note
  tools on every window, so a window may run tool rounds (template selection
  included); the request prefix is still identical across windows, which is
  what lets the server reuse its KV cache.
  Its `num_predict` is capped at `note_predict_cap()` (`MEM_LIVE_NOTE_MAX_CHARS`
  at `LIVE_PROMPT_CHARS_PER_TOKEN` plus the `MEM_LIVE_MIN_NUM_PREDICT` margin,
  and never above the context-derived budget), so the worst case is a maximal
  note. The job publishes `window`/`windows` on `live_note_job` as each window
  starts (the dashboard renders `window 2/3`), plus the job `phase` and the
  latest tool call (`tool`, `toolCalls`), so the banner names the phase and the
  lookup in flight; a multi-minute rebuild stays legible while it runs. Every note-window call
  passes the JSON response format, and the note structure is repaired at most
  once, at the end, riding the last window's commit rather than each window's.
  **Incremental updates are unchanged**: `mode:"unconsumed"` keeps the
  pause-based windows, the continuation history, the tools and the per-window
  structure repair.
- Editing or deleting a raw segment whenever no recording is active (any
  transcription status) removes its speech from the reconstructed text,
  rederives affected blocks from remaining raw sources, and
  chains an incremental note refresh; while recording it only marks/reconstructs
  in background mode (or stays dirty for pause with the flag off). When the
  affected block had already been noted, invalidation (and a reconstruction pass
  that drops/rewrites a noted block) appends its old snapshot to
  `:Transcription.reconstructedNoteChanges` (`action` `edited` or `removed`).
  The next incremental note job receives those snapshots in the `REMOVED OR
  EDITED SPEECH` prompt block as well as any unnoted blocks, and still runs when
  a deletion leaves no unnoted speech at all, so the note's corresponding
  section is removed or corrected. The pending snapshots are cleared only after
  the complete note job commits; a failed job leaves them for retry. A full
  rebuild ignores and clears them because it rewrites the note from current
  blocks.
- The Live tab receives job/gate/transcript status as SSE messages
  (`live_note_job`, `live_note_updated`, `live_transcript_updated`,
  `live_transcript_job`, `live_gate_released`, `live_gate_state`) and refreshes
  the detail once when a job reaches a terminal state or the SSE stream
  reconnects. It never polls `/api/live/transcriptions/{id}/status`.
- **Dashboard layout and guards.** The Transcription tab's primary pane
  (`#live-reconstructed-transcript`) renders the reconstructed transcript as
  plain pre-wrap text with a `No reconstructed speech yet.` empty state; raw
  ASR batches live below in a collapsible `<details id="live-raw-segments">`
  with a live count and the existing per-row edit/delete controls. Raw rows stay
  editable evidence; a transcript SSE update re-renders only the reconstructed
  pane, so an open raw edit field is not clobbered, and stale-id/revision or
  selection-token guards reject late snapshots from another transcription.
  While recording, **Update now**/**Rebuild note** are disabled and their routes
  refuse with `409` (the note pane explains updates happen on pause); Delete is
  disabled while recording, a job is busy, a transcript job is active or the gate
  is pending. While a transcript job is queued/running
  (`liveTranscriptJobActive`), **Update now**/**Rebuild note** stay disabled and
  re-enable on the terminal `live_transcript_job` SSE event. The browser no
  longer optimistically calls `summarizeLive()` on the `paused` WebSocket ack —
  the server schedule owns the pause pipeline.

### Stale statuses repair themselves, and the boot resets the rest

A status is a property of the *row*, and the code that would correct it lives
in paths a crash can skip. The WS route writes `recording` after
`begin_recording` and writes `paused` in its own `finally` — so a tab reload,
a dropped socket or a server restart removes exactly the code that would have
corrected the row, which is why a week-old transcript still said **Recording**
while Start looked free and every press answered 409.

- **The gate is the truth about whether a socket is open.**
  `LIVE_GATE.is_recording(user_id)` is what the route itself refuses a second
  connection on, so a `recording` row read while the gate is free is
  *provably* stale. `_repair_stale_recording` /
  `repair_stale_recording_status` (live_jobs.py) rewrite exactly that shape
  to `paused` and log a WARNING — a silent rewrite of a status this visible
  would be undiagnosable later. **Both read paths repair lazily**: `_live_detail`
  and `api_list_live_transcriptions` wrap every row they return, so the repair
  costs nothing unless a stale row is actually read. A `recording` row under a
  *held* gate is left alone — the socket is real.
- **A `processing` row is dead by a different mechanism.** The restart that
  strands it also deleted the in-memory job registry it points at, so
  `/status` answers `idle` below a row that still claims a note is being
  written.
- **Boot resets both, vault-wide.** `db_reset_dead_session_statuses()` runs in
  the lifespan (`recording`→`paused`, `processing`→`error`), before the app is
  serving: no gate can be open while it starts, so there is no per-user
  question to ask and no maintenance lock to hold. The function returns
  `{ok, recordingReset, processingReset}` (`ok: False` + a WARNING when the
  graph is unreachable — a boot that cannot see the graph must not turn into a
  failed startup) and the lifespan prints the counts when either is non-zero.
- **Start is disabled by the row, and refused by the row.**
  `renderLiveControls` disables Start on `t.status === 'recording'` in
  addition to the local `liveRecording` flag — the flag is cleared the instant
  a capture ends, but a row the server has not repaired yet still names a
  recording, and starting against it is a guaranteed 409. `startLiveRecording`
  then refuses with a toast when `liveDetail.transcription.status ===
  'recording'` instead of sending the request, turning the old "an error
  happened" into "the server still shows this recording as active — wait a
  moment and try again". `StaleRecordingRepairTests` and
  `DeadSessionStatusResetTests` drive the lifted helpers; the client half is
  pinned in `LiveGateRaceTests`.

### The ASR token is per user and write-only

The token is the user's own asr-mcp API key. It lives in `sessions.db`
(`asr_tokens`) because the WebSocket proxy must replay it as `X-API-Key`; that
is also why it is plaintext at rest. **No endpoint returns it.** `GET` answers
`{set, hint}` with a short suffix, and `PUT` validates the value against
asr-mcp before storing it, so "saved" means accepted. The Setup card explains
that recording is disabled until a key exists, and the Live tab repeats it with
a numbered path to Setup. The browser never holds the key.

**The key field is a `type="password"` input, so it must live inside a real
`<form>`.** It was in a `<div>`, which Chrome reports as *"Password field is not
contained in a form"* on every Setup visit and which leaves a password manager
free to offer to save the asr-mcp key under this site. The form's `onsubmit`
calls `saveAsrToken()` and returns false, so Enter in the field saves too, and
**only the Save button is `type="submit"`** — a `<button>` inside a form submits
by default, so "Test saved key" and "Clear" carry an explicit `type="button"` or
they would run `saveAsrToken()` on the way (Clear toasted "Paste an asr-mcp API
key first" before clearing anything). Both halves are pinned by
`SetupPageAuthGuidanceTests` in `test_auth_guard.py`, and each was
mutation-checked by reverting it.

`MEM_ASR_WS_URL` defaults to
`ws://host.docker.internal:8087/api/asr/ws/stream`; the container needs the
`host.docker.internal:host-gateway` extra host, and asr-mcp must be reachable on
that address. The proxy appends `?language=` from the transcription.

**The token is checked with a plain HTTP GET, not a WebSocket handshake.**
`PUT /api/settings/asr-token` used to prove a key by opening a throwaway
transcription socket, and asr-mcp answers a handshake by loading the ASR model —
so "test my key" cost a full model load on the same 4 GB card, against the same
rule the priority gate exists to enforce. It now calls `GET /api/asr/languages`
with `X-API-Key`, which asr-mcp serves from a static list with no model. The URL
is derived from `MEM_ASR_WS_URL` by `asr_languages_url()` in `live_notes.py`
(ws→http, wss→https, `/ws/stream` → `/languages`), so there is one address to
configure rather than two. `404` (an asr-mcp without that route) falls back to
the old handshake rather than refusing a valid key, and the result contract is
unchanged: `accepted` stores it, `rejected` (401/403) is a 400, everything else
is a 503. The probe lives in `gui.py`, so `live_notes.py` still imports nothing
but the stdlib.

The proxy closes with `4401` unauthenticated, `1008` bad origin, `4403` not
owned, `4409` token missing, and `4502` service unavailable or already
recording. Those numbers are what the browser uses to clear the local token flag
and show the right recovery step.

The `1008` decision is `origin_allowed` in `live_notes.py`: the `Origin`
header's scheme+host must equal `BASE_URL`'s. An absent `Origin` is allowed
(a scripted client sends none, and it still needs the session cookie). A
literal `null` origin is refused, since sandboxed iframes send that. When
`BASE_URL` is unset or relative there is nothing to compare against, so it
falls back to the request's own origin, and refuses if that is unavailable
too.

### The reverse proxy must forward the Upgrade headers

`/api/live/stream/{id}` is the only WebSocket route in the app, and nginx does
not proxy it as one by default. `Upgrade` and `Connection` are **hop-by-hop**
headers: nginx drops them unless a location names them explicitly, so the
handshake arrived at uvicorn as an ordinary `GET`. No `WebSocketRoute` can match
an http scope, the request fell through every route to the catch-all
`web_app.mount("/", McpAuthGuard(mcp_app))`, and the browser got the **MCP
guard's 401** — a message about an access key, for a request that carried a
session cookie. This is why `nginx_snippet.conf` has a dedicated
`location /mem-mcp/api/live/stream/` (longest prefix wins over `/mem-mcp/`)
with `proxy_http_version 1.1`, `proxy_set_header Upgrade $http_upgrade` and
`proxy_set_header Connection "upgrade"`, plus `proxy_buffering off` and a 24h
read timeout because the connection is a live audio stream.

Two consequences worth keeping:

- **The app answers a plain GET with `426 Upgrade Required`.** A dedicated HTTP
  route exists beside the WebSocket route purely to explain the misconfiguration,
  and it logs the same thing. Without it the only symptom is the MCP guard's 401,
  which points at the wrong credential and sends the operator looking in the
  wrong file. Keep the route: a proxy mistake is undiagnosable from a 401 alone.
- **No `map` block with `$connection_upgrade`.** The snippet is included inside
  `server {}`, where a `map` is a syntax error, so the value is the literal
  `"upgrade"`. That is correct here because the location matches one path that
  is only ever a WebSocket.

### Files and tests

- `live_notes.py` is **stdlib-only** (`json`, `math`, `os`, `re`, `struct`,
  `threading`, `urllib.parse`) so every prompt, budget, validation, windowing,
  origin, pause-tail and gate decision is called by `test_live_notes.py` on a
  machine with no DB drivers. Do not import `common`, a logger or a database
  client into it. It also owns the continuation helpers
  `assistant_note_turn`, `live_history_chars`, the `history_chars` argument of
  `live_output_budget`, and `LIVE_CONTINUOUS_DEBOUNCE_MS` (from
  `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS`, default 1500).
- `live_transcript.py` is the dependency-light reconstruction module (stdlib plus
  `format_timestamp` and `LiveNoteError` from `live_notes.py`): the reconstruction
  prompt/schema, `render_reconstructed_text`, `context_tail_blocks`,
  `build_reconstruct_prompt`, `parse_reconstruction_json` and
  `blocks_to_note_segments`. Do not import a DB driver, app logger or `common`
  into it.
- `live_manager.py` is the pure facade over the four live-notes modules.
  `live_storage.py` owns transcription/segment CRUD, reconstructed blocks and
  revisions (`db_get_transcript`, `db_commit_transcript_revision`,
  `db_list_transcript_blocks`, `db_list_reconstructable_segments`,
  `db_mark_transcript_blocks_noted`, `db_invalidate_transcript_segments`),
  consumption markers, note links and candidates; `live_corrections.py` owns
  correction rules CRUD, client rules, preview/apply and change summaries;
  `live_jobs.py` owns the in-memory continuation cache (`_NOTE_HISTORY`,
  `_history_messages_for_job`, `_remember_note_history`, `clear_note_history`,
  `_note_fingerprint`), the transcript job registry (`_TRANSCRIPT_JOBS`,
  `start_transcript_job`, `clear_transcript_job_state`), the continuous
  scheduler (`notify_live_segments_stored`, `_continuous_after_debounce`,
  `_kick_continuous_job`, `_schedule_continuous_if_dirty`), the pause pipeline
  (`schedule_pause_pipeline`, `schedule_note_pipeline`, `_run_pause_pipeline`)
  and the `live_note_updated`/`live_transcript_updated` payloads;
  `live_pipeline.py` owns both job runners (`_run_transcript_job`,
  `_refresh_transcript`, `_run_note_job`, `_refresh_note`) and
  `TranscriptCommitConflict`.
- `gui.py` owns the WebSocket proxy, worklet route and REST surface, including
  the segment-edit/delete and transcription-delete `409` guards, manual note
  action deferral/chaining, correction-sweep transcript guard, detail
  `transcript`/`transcriptJob` fields and user-scoped transcript SSE events.
- `templates/dashboard.html` owns `LiveCapture`, the tab, panes and SSE-driven status;
  `templates/live-worklet.js` is vendored unchanged from asr-mcp and served by
  an authenticated route, not a `StaticFiles` mount.
- `test_live_notes.LiveCaptureAudioOrderTests` drives the dashboard's own
  `LiveCapture.start()` through the node fake-DOM harness borrowed from
  `test_share_endpoints._NODE_HARNESS`, because the ordering it pins is invisible
  in the source — two `await`s swapped look equally correct — and the failure it
  prevents produces no exception to assert on. It skips when `node` is absent,
  like the render tests that own the harness.
- `test_live_notes.PauseTailTests` is split the same way, and for the same
  reason: the frame builder is **called** (order, 24-byte shape, channel 0,
  all-zero PCM, the 320 ms…2 s window, `silence_ms=0`), while the ordering that
  matters lives at one call site and is read from it — flush frames, then await
  the ack, then close. A behavioural test of the builder cannot see a swapped
  pair of `await`s in `close_upstream`, and that swap is the whole bug.
- `test_live_notes.StopCleanupTests` executes the shipping `live_stream` route
  against a fake socket/upstream to pin Stop teardown under writer/watchdog
  cancellation, tail flush failure, drain timeout and a cancelled reader, plus a
  browser socket that disconnects mid-stop (the tail is still queued/stored and
  the `stats` ack still drains, the forward warning logs once, a failure after an
  earlier success still stores the tail, and `CancelledError` from forwarding
  propagates instead of being swallowed). `LiveCaptureAudioOrderTests` additionally
  covers old-socket isolation and late CONNECTING-socket close around a newer
  capture; `LivePanelPushTests` covers user-selection and same-id new-cycle races
  during the stop list fetch, plus failed-Start preservation of remembered gate
  state.
- New classes in `test_live_notes.py` pin the continuation and note-job
  contract: `LiveContinuationTests` (canonical assistant turn, history char
  count, budget incl. history, system-prompt authority sentence, exported
  debounce knob), `LiveContinuationCacheTests` (fingerprint ignores reference
  order, changes with title/text/refs, copy-on-read, every mismatch drops, clear
  scoped), `ContinuousSchedulerTests` (default no-op, coalescing, active-job
  guard, dirty resume, logged start errors), `LiveNoteUpdateEventTests`
  (snapshot payload only, write/mark before publish, both events, failing push
  does not fail commit), `ContinuousConfigTests` (knob documented and
  forwarded), plus `LivePanelPushTests` note-update/other-transcription/no-poll
  cases and `NoteCallRetryTests`/`JobContractTests` history seed, retry,
  tool-refresh, label and invalidation cases. The continuous scheduler now
  starts transcript jobs, never note jobs.
- `test_live_transcript.py` is the reconstruction suite: it imports
  `live_transcript.py` directly and lifts the shipping `live_storage.py`,
  `live_corrections.py`, `live_jobs.py`, `live_pipeline.py`, `gui.py` and
  `dashboard.html` surfaces with `ast.get_source_segment` and the
  Node fake-DOM harness. Its classes are `RenderTextTests` (`[mm:ss] Speaker:
  text` paragraphs, deterministic order, empty blocks skipped),
  `ContextTailTests`, `ReconstructPromptTests` (faithful/no-summary, boundary
  repair, spoken corrections/editing instructions, original language, schema),
  `ParseReconstructionTests` (strict JSON, source-id coverage, unknown/missing/
  duplicate/cross-boundary/mixed-consumed rejection, time anchoring),
  `BlocksToNoteSegmentsTests`, `TranscriptStorageTests` (node fields,
  revision-guarded commits, dirty markers, first-reconstruction `notedRevision`
  migration), `TranscriptInvalidationTests` (raw edit/delete/correction
  rederivation), `TranscriptJobTests` (statuses, cancellation/deferral,
  serialization, debounce, retry/errors, SSE), `LiveApiRouteTests` (detail/list
  shapes, 409 guards, paused/recording raw-edit behavior, manual action
  deferral/chaining, correction-sweep 409, user scoping), `MemoryReexportTests`,
  `PausePipelineTests` (server-side Pause/Stop trigger, reconstruct-then-note
  chaining, failed/deferred reconstruction skips the note stage, coalescing),
  `NoteFromTranscriptTests` (reconstructed block input, notedRevision and source
  consumption only after success, rebuild all, references/tools/continuation),
  and `LiveTranscriptPanelTests` (reconstructed primary pane, collapsible raw
  segments, stale-id/revision guards, open raw editor protection, paused-ack no
  auto-summarize, recording-time note controls disabled, mobile scroller).
  Tests stay dependency-light: no DB driver imports in either live suite.
- Run `python3 -m unittest ... test_live_notes tests.test_live_transcript` with
  the rest of the suites. The template script must pass the extraction +
  `node --check` harness after any edit; `py_compile` cannot see a JS syntax
  error.
### Note templates (model-selected, built-in)

Note structure is chosen by the model, not hardcoded per situation. The
built-in catalog is fixed in code (`mem-mcp/src/mem_mcp/api/live_notes.py`,
`NOTE_TEMPLATES` / `LOAD_NOTE_TEMPLATE_TOOL`): `general` (thematic work
notes: context & why / key points / implications per theme, ending in
action items), `todo_list` (deduplicated checklist with open questions and
blockers), `presentation_prep` (story arc: situation, complication, key
message, storyline, evidence/examples, action items), `reading_notes`
(document/reading takeaways split from the speaker's reflections),
`doc_draft` (purpose, executive summary, structured outline, gaps), and
`client_prep` (meeting objective, context, talking points, questions,
pushback, action items). When no template is set yet, the model MUST call
`load_note_template` to select the appropriate one before rewriting the note;
when a template is already set (chosen in the dashboard, or selected earlier),
its instructions are sent with the prompt and the tool is not offered. The
selected id is stored on
`:Transcription.noteTemplate` and reused for later windows/rebuilds (fallback
`general` if the model does not select). Templates control structure only; the
base rules still apply: use only stated information and do not invent facts,
names, dates, owners, numbers, or tasks.

- E2E expectations after deployment: a full sample recording yields a
  reconstructed transcript covering all audio including the final tail (all ASR
  batches), streams `live_transcript_updated` during background mode, and runs
  **zero** note jobs/notes while recording; on pause the server triggers exactly
  one background incremental note job whose snapshot arrives over
  `live_note_updated` and the pane settles; a second pause/resume cycle verifies
  incremental note input and transcript continuity; flag-off runs reconstruct on
  pause before the note; paused raw edit/delete removes speech and refreshes the
  note without re-summarising unchanged speech.
- Two guards live outside this file because the thing they protect is outside
  it. `test_auth_guard.WiringTests.test_the_live_audio_route_forwards_the_websocket_upgrade`
  reads `nginx_snippet.conf` and asserts the `Upgrade`/`Connection` directives,
  since no Python test can see a proxy config that is deployed by hand.
  `test_live_notes.AsrProxyTests.test_a_plain_http_handshake_is_answered_with_the_reason`
  calls the 426 route, and `AsrTokenProbeTests` drives the probe against a fake
  `httpx` client — including that a `200` never opens a socket, because the
  socket is the model load the change exists to avoid.
