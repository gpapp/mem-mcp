# Live Transcript Reconstruction Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Reconstruct raw ASR-batch segments into a faithful continuous transcript during recording, and update the note incrementally in the background only when recording pauses.

**Architecture:** A pure helper module (`live_transcript.py`) owns reconstruction prompt/parser/rendering and block-to-note adapters. `live_manager.py` gains transcript block persistence, a serialized transcript job, a pause pipeline that reconstructs then runs the existing note job from reconstructed blocks, and repurposes the continuous debouncer from note jobs to transcript jobs. `gui.py` and `dashboard.html` expose/drive `live_transcript_updated` and `live_transcript_job` over SSE; raw segments remain editable evidence.

**Tech Stack:** Python 3.11+/FastAPI/Neo4j/httpx, asyncio, existing Ollama chat helpers, browser JavaScript + existing Node fake-DOM test harness, unittest.

**Spec:** `docs/superpowers/specs/2026-12-18-live-transcript-reconstruction-design.md`

## Global Constraints

- `MEM_LIVE_BACKGROUND_SUMMARIZE=1` permits continuous transcript reconstruction while recording; `=0` is audio-first: no LLM/embedding work while the recording socket is open, but pause runs reconstruction then incremental note update in background.
- Keep `MEM_LIVE_BACKGROUND_SUMMARIZE` and API `backgroundSummarize` names for compatibility; change documented meaning to continuous transcript reconstruction.
- No note updates while recording (automatic or manual Update now/Rebuild); note updates trigger automatically on transition to `paused` (Pause and Stop) or manual actions while paused.
- Raw `:TranscriptionSegment` rows are never rewritten by reconstruction; they remain editable/deletable evidence.
- Reconstructed speech is faithful continuous speech, not summary; spoken self-corrections/editing instructions are applied (for example "meet Tuesday… sorry, Wednesday", "remove the last sentence"), original language preserved, no invented content.
- `live_notes.py`, `live_transcript.py`, and tests stay dependency-light (no DB drivers/app imports); Python 3.11+ `asyncio.CancelledError` is a `BaseException` and cleanup/status/gate release must survive it.
- SSE-only live UI: no `/status` polling. Keep existing stop/pause/resume tail-flush, gate-release, stale-refresh and socket-ownership guarantees.
- `reconstructedRevision` on a raw segment is `0`/absent when dirty/unreconstructed and set to the commit's positive transcript revision when included; never test dirty by comparing it to the transcription's current revision.
- Existing notes/references/auth/sharing/savepoint behavior is preserved; new fields/events are user-scoped.

## Review Focus

- **Existing recording already has a consumed note and raw segments:** first reconstruction must initialize `notedRevision` so old consumed speech is not re-summarized while new/unconsumed speech is still included. Pin in Task 3 and Task 4.
- **Quick pause → resume while reconstruction is in flight:** default mode must cancel/defer without committing partial window or running the note stage; background mode may continue. Pin in Task 3 and Task 4.
- **Raw segment edit/delete while reconstruction runs or while paused:** active transcript job returns 409; paused mutation invalidates all still-existing block sources, re-derives block text, removes deleted speech, and refreshes note incrementally. Pin in Task 2, Task 5.
- **Spoken self-correction spanning a batch boundary or a settled block:** raw text stays verbatim, reconstructed text reflects the corrected final wording, settled block gets a new `modifiedRevision` so next pause note includes it. Pin in Task 1, Task 3.
- **Stale transcript SSE/detail while user switches recordings or opens raw editor:** old snapshot must not overwrite active selection; open raw edit field stays intact. Pin in Task 6.

---

### Task 1: Pure reconstruction helpers and tests

**Files:**
- Create: `mem-mcp/src/mem_mcp/api/live_transcript.py`
- Create: `mem-mcp/tests/test_live_transcript.py`
- Reference: `mem-mcp/src/mem_mcp/api/live_notes.py` (`format_timestamp`, `LiveNoteError`, `segment_windows` patterns)

**Interfaces:**
- Consumes: `live_notes.format_timestamp`, `live_notes.LiveNoteError` (pure imports only).
- Produces:
  - `RECONSTRUCT_SYSTEM_PROMPT: str`
  - `render_reconstructed_text(blocks: list[dict]) -> str`
  - `context_tail_blocks(blocks: list[dict], max_chars: int) -> list[dict]`
  - `build_reconstruct_prompt(previous_text: str, dirty_segments: list[dict]) -> str`
  - `parse_reconstruction_json(raw: str, window_segments: list[dict]) -> list[dict]`
  - `blocks_to_note_segments(blocks: list[dict]) -> list[dict]`
- Block shape: `{"id", "order", "speaker", "startSec", "endSec", "text", "sourceSegmentIds", "modifiedRevision", "notedRevision"}`. Parsed block shape is the content subset `{speaker,startSec,endSec,text,sourceSegmentIds}`.
- Runtime check: `cd /data/opt/mem-mcp/mem-mcp && python3 -m unittest tests.test_live_transcript -v`

- [ ] **Step 1: Write failing tests in `tests/test_live_transcript.py`.**

  Pin exact rendered format: blocks sorted in list/`order`, blank line between blocks, `[mm:ss] Speaker: text` (or `[mm:ss] text` when speaker empty); empty-text blocks skipped. Test `test_render_reconstructed_text_uses_speaker_paragraphs_and_natural_timestamps` and `test_context_tail_blocks_keeps_last_block_even_when_over_budget`.

  Test prompt requirements with exact substrings: `test_reconstruct_prompt_requires_faithful_speech_not_summary`, `test_reconstruct_prompt_includes_batch_repair_and_spoken_corrections` (must contain rules for merging batch cuts, preserving all names/numbers/details, no invented content, translating nothing, spoken self-corrections/“remove the last sentence”, and supplying source segment ids). Include raw segments as `id`, timestamp range, speaker, text, and previous context text.

  Test parser: `test_parse_reconstruction_json_returns_validated_blocks` (accepts `{"blocks":[...]}`, derives missing times from source min/max and clamps supplied times, preserves only content keys); `test_parse_reconstruction_json_rejects_unknown_source_ids`, `test_parse_reconstruction_json_rejects_missing_source_coverage`, `test_parse_reconstruction_json_rejects_empty_text_or_blocks`, `test_parse_reconstruction_json_rejects_block_mixing_consumed_states`, `test_parse_reconstruction_json_rejects_block_crossing_raw_boundary`. All failures raise `ln.LiveNoteError` (import `live_notes as ln` and `live_transcript as lt`).

  Test `blocks_to_note_segments`: each block becomes `{id: blockId, blockId, sourceSegmentIds, speaker, startSec, endSec, text, boundary: True}` so existing `format_segments`/`segment_windows` split at block boundaries; test `test_blocks_to_note_segments_marks_each_block_as_paragraph_boundary`.

- [ ] **Step 2: Run tests to verify RED.**

  Run: `cd /data/opt/mem-mcp/mem-mcp && python3 -m unittest tests.test_live_transcript -v`
  Expected: import/attribute failures (module/functions missing).

- [ ] **Step 3: Implement `live_transcript.py` minimally.**

  Define `RECONSTRUCT_SYSTEM_PROMPT` with the faithful/no-summary, batch-boundary repair, preserve-all-details, original-language, spoken self-correction/editing-instruction rules, and JSON `{"blocks":[{"speaker","startSec","endSec","text","sourceSegmentIds"}]}` output. `render_reconstructed_text` uses `format_timestamp` and deterministic block order; `context_tail_blocks` walks reversed blocks until rendered char budget (always keeps at least last non-empty block) and returns original order.

  `build_reconstruct_prompt` renders a read-only previous transcript section (or `(none)`) and a numbered/raw-segment section showing each `id`, `[mm:ss-mm:ss]`, speaker and verbatim text, then the required JSON schema.

  `parse_reconstruction_json` extracts one JSON object (reuse `_json_object` logic/local strict parser; fences allowed), requires non-empty `blocks`, validates text/speaker/times/source ids, requires union of source ids equals every input window segment id, requires every block's source segments to share the same truthy/falsy `consumedBy` state and not cross a raw segment with `boundary=True` (for ordered inputs: a block cannot include ids from both sides of a boundary segment), clamps/derives `startSec`/`endSec` from source segments, and raises `LiveNoteError` with a clear reason otherwise.

  `blocks_to_note_segments` maps content fields as above.

- [ ] **Step 4: Run tests GREEN and commit.**

  Run: `cd /data/opt/mem-mcp/mem-mcp && python3 -m unittest tests.test_live_transcript -v`
  Expected: PASS; `python3 -m py_compile src/mem_mcp/api/live_transcript.py tests/test_live_transcript.py`.
  Commit: `git add mem-mcp/src/mem_mcp/api/live_transcript.py mem-mcp/tests/test_live_transcript.py && git commit -m "feat(live): add transcript reconstruction helpers"`

---

### Task 2: Transcript persistence and invalidation helpers

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Test: `mem-mcp/tests/test_live_transcript.py` (add `TranscriptStorageTests`, `TranscriptInvalidationTests`, reusing `test_live_notes._lift_manager_function`/fake-driver patterns where appropriate; source-order pins where Cypher cannot run)

**Interfaces:**
- Consumes: Task 1 `render_reconstructed_text`.
- Produces in `live_manager.py`:
  - `db_get_transcript(transcription_id: str, user_id: str) -> Optional[dict]` returning `{"text": str, "revision": int, "throughSeq": int, "blocks": list[dict], "updatedAt": stamp}`; malformed/absent block JSON safely becomes `[]`.
  - `db_list_transcript_blocks(transcription_id: str, user_id: str, only_unnoted: bool = False) -> list[dict]`.
  - `db_list_reconstructable_segments(transcription_id: str, user_id: str) -> list[dict]` returning raw segments where `seg.reconstructedRevision IS NULL OR seg.reconstructedRevision = 0`, ordered by `seq`, with `_segment_dict` fields plus `reconstructedRevision`.
  - `db_commit_transcript_revision(transcription_id: str, user_id: str, blocks: list[dict], included_segment_ids: list[str], through_seq: int, base_revision: int) -> Optional[dict]`; returns None on revision mismatch, otherwise increments revision, writes JSON blocks/rendered text/throughSeq `max(existing, through_seq)`, sets `seg.reconstructedRevision = newRevision` on included existing segments, returns the updated transcript dict.
  - `db_mark_transcript_blocks_noted(transcription_id: str, user_id: str, block_revisions: dict[str, int]) -> int`; for each block id, sets `notedRevision = max(current, revision)` when `modifiedRevision == revision` (or current < revision); returns count changed.
  - `db_invalidate_transcript_segments(transcription_id: str, user_id: str, segment_ids: list[str]) -> dict` returning `{"dirtySegmentIds": [...], "removedBlockIds": [...], "transcript": <db_get_transcript result>}`:
    * affected blocks = blocks whose `sourceSegmentIds` intersect input segment ids;
    * reset `reconstructedRevision = 0` on all still-existing raw segments that fed affected blocks;
    * remove input/deleted ids from affected blocks' source lists; drop a block if its source list becomes empty;
    * if blocks were dropped, immediately commit a new revision/updated text so deleted speech disappears even with no remaining dirty source; otherwise leave old block text temporarily until reconstruction replaces the block whose remaining sources are dirty.
- Modify existing `release_note_segments(note_id, user_id)` so linked transcriptions also clear every block's `notedRevision` to `0` (alongside existing raw segment release).
- Runtime check: `cd /data/opt/mem-mcp/mem-mcp && python3 -m unittest tests.test_live_transcript -v`

- [ ] **Step 1: Write failing storage/invalidation tests.**

  Assert `db_get_transcript` empty defaults (`text=""`, revision 0, throughSeq 0, blocks `[]`) and JSON parsing. Assert `db_commit_transcript_revision` writes revision +1, rendered text, `reconstructedThroughSeq = max(existing, through_seq)`, segment markers = new revision, and rejects stale `base_revision` with None. Assert `db_mark_transcript_blocks_noted` updates only matching block revisions and leaves notices for newer `modifiedRevision` untouched. Assert `db_invalidate_transcript_segments` resets every still-existing source segment marker to `0`, strips deleted id, removes emptied block + commits revision, and returns remaining dirty ids. Assert source/order of `release_note_segments` clearing noted markers for linked transcriptions.

- [ ] **Step 2: Verify RED** with the command above; expected missing function/attribute or old behavior failures.

- [ ] **Step 3: Implement the helpers with Cypher consistent with existing live_manager helpers.**

  Use `json.loads`/`json.dumps` for `reconstructedBlocks`; `t.reconstructedText`, `t.reconstructedRevision`, `t.reconstructedThroughSeq`; `seg.reconstructedRevision = 0` reset; `_stamp` for timestamps; `_require_driver()` session pattern. Do not rewrite raw segment text/speaker fields. Update `release_note_segments` query to collect linked transcription ids before removing `t.noteId`, then clear block `notedRevision` in their JSON.

- [ ] **Step 4: Verify GREEN and commit.**

  Run tests + py_compile. Commit: `git add ... && git commit -m "feat(live): persist reconstructed transcript blocks"`

---

### Task 3: Transcript job, prompt calls, and continuous scheduler repurpose

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Modify: `mem-mcp/src/mem_mcp/api/live_notes.py` (only add generic `subject` wording/failure exception if needed; keep pure)
- Test: `mem-mcp/tests/test_live_transcript.py`; update `ContinuousSchedulerTests` in `mem-mcp/tests/test_live_notes.py` for changed scheduler target.

**Interfaces:**
- Consumes: Tasks 1–2 helpers; existing `_call_live_llm`, `_set_job`, `_user_lock`, `_still_current`, `LIVE_GATE`, `publish_db_event`, `live_output_budget`, `LIVE_WINDOW`, `segment_windows`.
- Produces:
  - `start_transcript_job(transcription_id: str, user_id: str) -> Optional[dict]`
  - `transcript_job_status(transcription_id: str, user_id: str) -> Optional[dict]` (idle status when no job, matching `note_job_status` shape)
  - `transcript_job_active(transcription_id: str, user_id: str) -> bool`
  - `clear_transcript_job_state(transcription_id: str) -> None` (cancel active task/timer and pop job/continuous entries)
  - `_transcript_job_public(job: dict) -> dict` payload `{transcriptionId,status,phase,revision,error,startedAt,finishedAt}`
  - `_run_transcript_job(job: dict) -> None`, `_refresh_transcript(job: dict) -> None`
  - `_publish_transcript_job_event(user_id: str, payload: dict) -> None`, `_announce_transcript(job: dict) -> None`
  - Transcript event names: `live_transcript_job`, `live_transcript_updated`.

- [ ] **Step 1: Write failing job/scheduler tests.**

  Cover:
  - `test_start_transcript_job_requires_dirty_segments` (ValueError when none; returns existing active job if queued/running).
  - `test_transcript_job_commits_windows_and_publishes_updates`: fake two dirty windows -> each prompt has context + raw ids; commit increments revision; marks segments; publishes `live_transcript_job` run/done and `live_transcript_updated` with `{transcriptionId, transcript:{text,revision,updatedAt,throughSeq}}`; no raw segment text changes.
  - `test_first_reconstruction_preserves_existing_consumed_note`: window has all source segments with `consumedBy` set -> new blocks get `notedRevision == modifiedRevision`; mixed/unconsumed block gets `notedRevision == 0`; raw window selection does not merge across boundary/consumed-state changes (via parser validation).
  - `test_spoken_correction_reopens_settled_block`: output replacing source ids of a settled block gives new `modifiedRevision` and keeps `notedRevision < modifiedRevision`; old unchanged settled blocks stay intact.
  - `test_transcript_job_failure_leaves_previous_transcript_intact`: parse/LLM failure logs ERROR, job `error`, no commit/segment markers/publish transcript update.
  - `test_dirty_segments_retry_after_restart_or_failed_job`: after clearing in-memory job state, dirty marker `reconstructedRevision=0` still selects the segment and a new job reconstructs it; note stage can then consume it.
  - `test_default_mode_recording_cancels_transcript_job_to_deferred`: register cancel via `LIVE_GATE`/fake LLM, `begin_recording` cancels; job `deferred`, dirty remains, committed earlier window stands.
  - `test_clear_transcript_job_state_cancels_job_and_timer`.
  - Update `ContinuousSchedulerTests` in `test_live_notes.py`: `notify_live_segments_stored` debounces `start_transcript_job`, never `start_note_job`; background false no-op; active job leaves dirty and schedules next pass; `clear_continuous_state` cleanup still works.

- [ ] **Step 2: Verify RED** (`python3 -m unittest tests.test_live_transcript tests.test_live_notes -v`); expected failures for missing transcript job/new scheduler target.

- [ ] **Step 3: Implement transcript job and scheduler.**

  Add parallel transcript job map/lock (`_TRANSCRIPT_JOBS`, `_TRANSCRIPT_LOCK` or reuse `_JOB_LOCK` consistently; public job shape above). `start_transcript_job` calls `LIVE_GATE.assert_idle`, checks active job under lock, validates dirty segments (via `db_list_reconstructable_segments`; no dirty -> ValueError "There is no speech to reconstruct yet."), builds queued job with `generation = LIVE_GATE.current_generation(user_id)`, `revision = current transcript revision`, stores, announces `live_transcript_job`, and starts `_run_transcript_job`.

  `_run_transcript_job` acquires `_user_lock(user_id)`, checks `_still_current`, sets running, calls `_refresh_transcript`, handles `asyncio.CancelledError`/`NoteJobDeferred` as `deferred` (no commit for active window), `LiveNoteTooLong`/`LiveNoteError`/exceptions as `error` with clear log; in `finally` clears task and calls `_schedule_continuous_if_dirty`.

  `_refresh_transcript` loops windows of dirty raw segments (use `segment_windows` or equivalent char budget; never split raw segment). For each window: load current blocks/revision; choose bounded tail context via `context_tail_blocks(blocks, LIVE_WINDOW // 2)`; build prompt with `build_reconstruct_prompt(render_reconstructed_text(context), window)`; compute budget via `live_output_budget(len(prompt)+len(RECONSTRUCT_SYSTEM_PROMPT), history_chars=0)`, raise `LiveNoteTooLong` if not ok; call `_call_live_llm(job, prompt, RECONSTRUCT_SYSTEM_PROMPT, budget["budget"], parse=lambda raw: parse_reconstruction_json(raw, window), label=f"live_transcript {transcription_id} w{idx}/{total}")`; keep existing settled blocks unless their source ids intersect window (replace them); build new blocks with uuid4 ids, order sorted by (startSec, seq), `modifiedRevision=current_revision+1`, `notedRevision=modifiedRevision` iff every source raw segment in block has truthy `consumedBy` else `0`; call `db_commit_transcript_revision(..., base_revision=current_revision)`; on None raise `LiveNoteError`/retry window; publish `live_transcript_updated` snapshot after commit (guarded/logged, never failing commit) and update job revision. At end set done.

  Modify `_call_live_llm` only if needed so transcript error wording doesn't say “note”; add optional `subject: str = "note"` default preserving current messages, pass `"transcript"` for transcript calls.

  Repurpose `_CONTINUOUS`: `notify_live_segments_stored` marks dirty and schedules debounce as today; `_kick_continuous_job` calls `start_transcript_job` (log “continuous transcript job …”) instead of `start_note_job`; `_schedule_continuous_if_dirty` remains; `clear_continuous_state` also calls `clear_transcript_job_state` (or deletion hook does). `MEM_LIVE_BACKGROUND_SUMMARIZE=0` still returns False immediately.

- [ ] **Step 4: Verify GREEN and commit.**

  Run `tests.test_live_transcript tests.test_live_notes tests.test_mobile_layout`; py_compile. Commit: `git add ... && git commit -m "feat(live): reconstruct transcript in background jobs"`

---

### Task 4: Pause pipeline and note generation from reconstructed blocks

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py`
- Modify: `mem-mcp/src/mem_mcp/api/live_notes.py` (new pending exception if not present)
- Modify: `mem-mcp/src/mem_mcp/api/gui.py` (schedule pause pipeline on Pause/Stop after gate release)
- Test: `mem-mcp/tests/test_live_transcript.py`; update note-job fixtures/tests in `mem-mcp/tests/test_live_notes.py`, `mem-mcp/tests/test_live_notes.py` `StopCleanupTests`.

**Interfaces:**
- Consumes: Tasks 1–3; existing `start_note_job`, `_run_note_job`, `_refresh_note`, `_commit_note_window`, `_note_update_payload`, `db_list_segments` replaced for note inputs by blocks helpers.
- Produces:
  - `TranscriptReconstructionPending(RuntimeError)` (in `live_notes.py` or `live_manager.py`; exported through `memory.py` re-export if existing live symbols are re-exported there)
  - `schedule_pause_pipeline(transcription_id: str, user_id: str) -> None`
  - `schedule_note_pipeline(transcription_id: str, user_id: str, mode: str = "unconsumed") -> None`
  - `start_note_job` behavior change: raises `RecordingActiveError` while recording, raises `TranscriptReconstructionPending` if dirty segments exist, otherwise uses reconstructed blocks.
  - `_commit_note_window(job, note, note_id, segment_ids, block_revisions=None)` optional param; note jobs read only reconstructed blocks via `db_list_transcript_blocks` + `blocks_to_note_segments`.

- [ ] **Step 1: Write failing pause/note tests.**

  - `PausePipelineTests.test_pause_reconstructs_then_runs_incremental_note_in_order`: fake dirty segments + fake note no-op; assert transcript job completes before `start_note_job(..., "unconsumed")`; no-op note if no unnoted blocks.
  - `test_failed_reconstruction_skips_note_stage`.
  - `test_pause_pipeline_runs_reconstruction_when_background_flag_off`: pause path still reconstructs new segments then updates the note with background flag disabled; no LLM ran during the socket.
  - `test_repeated_pause_requests_coalesce_and_noop_when_no_new_speech`: duplicate schedule while pipeline active does not run concurrent note jobs; second pass with no unnoted blocks makes no note job.
  - `test_default_mode_resume_cancels_reconstruction_and_aborts_note_stage`.
  - `test_background_mode_allows_pause_note_job_to_continue_after_resume` (existing gate rules).
  - `test_manual_note_job_refuses_while_recording` and `test_start_note_job_refuses_pending_transcript_reconstruction`.
  - `NoteFromTranscriptTests.test_incremental_note_uses_only_unnoted_or_reopened_blocks`: blocks `notedRevision != modifiedRevision` selected; prompt shows reconstructed text, not raw batch fragments; source segment ids marked consumed and block `notedRevision` updated after commit; untouched noted blocks stay untouched.
  - `test_rebuild_note_uses_all_blocks_and_resets_noted_markers`.
  - `test_note_commit_marks_block_revision_only_on_success`.
  - Update existing note job/continuation fixtures in `test_live_notes.py` that fake `db_list_segments` to provide transcript blocks (or adapter helper) without weakening assertions.
  - Extend `StopCleanupTests`/pause source-order tests: `schedule_pause_pipeline` is called after `status paused` + gate end/announce, in both Pause branch and Stop finally, and not awaited on socket teardown path.

- [ ] **Step 2: Verify RED** with `python3 -m unittest tests.test_live_transcript tests.test_live_notes -v`.

- [ ] **Step 3: Implement pause pipeline and note input adapter.**

  Add per-transcription pause pipeline coalescing (one background task/dirty flag or serialized lock); `schedule_pause_pipeline` starts `_run_pause_pipeline` via `asyncio.create_task` and never raises into socket writer. Pipeline:
  1. If an active transcript job exists, await its task (or chain) without holding user lock; then if dirty raw segments remain, start and await a transcript job (run reconstruction; on `deferred`/error abort).
  2. If reconstruction failed/deferred, log warning and return (no note).
  3. If clean and unnoted/reopened blocks exist, call `start_note_job(tid, uid, "unconsumed")`; if `ValueError` no speech/no note work, log debug and finish. In `schedule_note_pipeline(..., mode)`, same pipeline but note mode passed through (`"unconsumed"`/`"all"`).
  4. Note pipeline reads blocks; `start_note_job` preflight builds `blocks = db_list_transcript_blocks(tid,uid, only_unnoted=(mode=="unconsumed"))`, maps via `blocks_to_note_segments`, computes `segment_windows`/candidates, stores block id→source ids/modifiedRevision map on job; `_refresh_note` iterates `segment_windows` of those pseudo-segments, builds note prompt through existing `build_live_prompt` unchanged, calls `_commit_note_window` with union raw source `segment_ids` and `block_revisions`. Modify `_commit_note_window` to accept optional `block_revisions`; after note/reference writes, mark source segments consumed (`db_mark_segments_consumed`) then `db_mark_transcript_blocks_noted` before `memory_changed`/`live_note_updated` publish. Keep `_note_update_payload` raw `segmentIds` behavior (raw source ids) for existing UI/tests.
  5. Update `start_note_job` to reject recording (`RecordingActiveError` with message "Note updates run when the recording is paused."), reject dirty transcript (`TranscriptReconstructionPending`), and change error text for empty input to transcript speech wording while keeping existing message key substrings where tests rely.
  6. Update note `consumedSegments`/metadata to count raw source segment ids while storing block revisions map for marking; ensure partial-window failures leave uncommitted block `notedRevision` untouched.
  7. In `live_stream` Pause branch after gate end/announce (after `await _announce_gate_release`) call `mem.schedule_pause_pipeline(transcription_id, user_id)`; in Stop `finally` after gate end/announce call same. Schedule only after tail/gate cleanup is complete; do not await it.

- [ ] **Step 4: Verify GREEN and commit.**

  Run focused tests; py_compile. Commit: `git add ... && git commit -m "feat(live): trigger note updates from reconstructed transcript on pause"`

---

### Task 5: API, SSE, route guards, and correction/delete integration

**Files:**
- Modify: `mem-mcp/src/mem_mcp/api/gui.py`
- Modify: `mem-mcp/src/mem_mcp/api/live_manager.py` (route helper support if needed)
- Test: `mem-mcp/tests/test_live_transcript.py`, `mem-mcp/tests/test_live_notes.py`

**Interfaces:**
- Consumes: Tasks 2–4; `_live_detail`, `api_summarize_live_transcription`, `api_reprocess_live_transcription`, `api_update_live_segment`/delete, `api_apply_corrections`, `api_delete_live_transcription`, `schedule_note_pipeline`, `schedule_pause_pipeline`, `transcript_job_active`.
- Produces:
  - `_live_detail` response adds `transcript` (`db_get_transcript` rendered fields `{text,revision,updatedAt,throughSeq}` without internal blocks) and `transcriptJob` (current job snapshot/idle).
  - Route guards as specified in design §7 and SSE events `live_transcript_updated`/`live_transcript_job`.
  - Raw edit/delete/correction invalidation schedules reconstruction/note pipeline as described.

- [ ] **Step 1: Write failing API/route tests.**

  Using lifted `gui.py` functions/route source pins like existing `AsrProxyTests`/`LivePanelPushTests`:
  - `test_live_detail_includes_transcript_and_transcript_job`.
  - `test_note_routes_refuse_while_recording_with_clear_409`: both summarize/reprocess map `RecordingActiveError` to 409.
  - `test_note_routes_refuse_or_queue_while_transcript_pending`: active transcript job -> 409; dirty no active -> `schedule_note_pipeline` called and 202 with queued note-job-shaped response.
  - `test_raw_segment_edit_delete_refuse_while_transcript_job_active` -> 409, and on success call `db_invalidate_transcript_segments`, then schedule continuous/pause pipeline (paused -> `schedule_note_pipeline`; recording background -> notify debounce).
  - `test_delete_transcription_refuses_while_transcript_job_active` -> 409 and success clears transcript job/continuous state.
  - `test_transcript_commit_publishes_live_transcript_updated_and_job_events` user-scoped payload shape.
  - `test_transcript_events_are_user_scoped`: transcript job/update events publish with the owning user id and only reach that user's SSE queue/detail; another user's transcription/events are not visible.
  - `test_correction_sweep_refuses_active_transcript_job_and_invalidates_changed_segments`: source/order pin + lifted behavior with fakes; changed segments invalidate blocks and schedule reconstruction/paused note pipeline for affected transcriptions.

- [ ] **Step 2: Verify RED** with `python3 -m unittest tests.test_live_transcript tests.test_live_notes -v`.

- [ ] **Step 3: Implement API/SSE/guards.**

  `_live_detail`: call `mem.db_get_transcript`, return only public transcript fields and `mem.transcript_job_status`. Keep list response existing fields. Note routes: check/route via `start_note_job` exceptions; catch `TranscriptReconstructionPending`: if `transcript_job_active` -> 409 "A transcript reconstruction is running. Wait for it to finish."; else call `mem.schedule_note_pipeline(tid,uid,mode)` and return 202 `{"job": <queued note-job-shape dict with mode, status=queued, phase=queued, transcriptionId, consumedSegments=0, changed=False, error=None, noteId=None, startedAt=None, finishedAt=None, recording=False>}`. Keep `_conflict` logging/status path.

  Raw edit/delete routes: before mutation, if `transcript_job_active` -> 409; after success call `db_invalidate_transcript_segments`; if dirty/removed blocks: if transcription status is `paused` (not gate recording) call `schedule_note_pipeline` (mode unconsumed) else if background mode call `await mem.notify_live_segments_stored`; if background off recording just leave dirty markers. For editing text/speaker, invalidate block even if speaker-only? yes source speech/block anchors could change; rederive. Delete transcription route already checks note job; add transcript job active -> 409; refresh `db_delete_transcription` hook clears transcript job/continuous state (Task3 `clear_transcript_job_state`).
  `db_delete_transcription` call `clear_transcript_job_state` alongside `clear_continuous_state`.

  Correction apply: in `api_apply_corrections` after maintenance claim check active transcript jobs for affected client (add `mem.transcript_jobs_active_for_client(user_id, client_id)` querying client's transcription ids against `_TRANSCRIPT_JOBS` or simpler in manager helper) and raise 409 before applying; modify `db_apply_corrections_to_client` to collect affected `transcriptionId`/segment ids while rewriting, call `db_invalidate_transcript_segments` per transcription, and return/schedule reconstruction (paused -> `schedule_note_pipeline`; background recording -> notify else dirty persists). For old tests using overridden `update_diary`/`update_memory`, keep compatible return keys and no scheduler when no loop (`get_running_loop` guarded).

  Ensure transcript job commit publishes `live_transcript_updated` only after graph commit; payload `{"transcriptionId": tid, "transcript": {"text","revision","updatedAt","throughSeq"}}`; `live_transcript_job` via `_publish_transcript_job_event` on queued/running/done/error/deferred.

- [ ] **Step 4: Verify GREEN and commit.**

  Run focused tests; py_compile. Commit: `git add ... && git commit -m "feat(live): expose reconstructed transcript over API and SSE"`

---

### Task 6: Dashboard reconstructed transcript pane and controls

**Files:**
- Modify: `mem-mcp/templates/dashboard.html`
- Test: `mem-mcp/tests/test_live_transcript.py` (Node fake-DOM harness; reuse `test_share_endpoints._NODE_HARNESS`/`LivePanelPushTests` patterns), update `tests/test_live_notes.py` JS tests that pin live DOM/control text.

**Interfaces:**
- Consumes: Task 5 detail/SSE contract.
- Produces DOM: `#live-reconstructed-transcript` primary pane, `#live-transcript-state` status line, `<details id="live-raw-segments">` wrapping existing `#live-segments` raw list, summary count `#live-raw-count`; JS functions `renderLiveTranscript()`, `onLiveTranscriptUpdated(data)`, `onLiveTranscriptJob(data)`, `liveTranscriptJobActive(job)`.

- [ ] **Step 1: Write failing UI harness tests.**

  - `test_transcription_pane_renders_reconstructed_primary_and_collapsible_raw_segments`: `#live-reconstructed-transcript` exists before `#live-raw-segments` details containing `#live-segments`; `renderLiveTranscript` renders `detail.transcript.text` and escapes HTML (use textContent/escHtml), empty state otherwise; raw count summary updates with `detail.segments.length`.
  - `test_dashboard_subscribes_to_transcript_sse_events`: initSSE registers `live_transcript_updated` and `live_transcript_job`.
  - `test_transcript_update_replaces_only_matching_active_detail_and_ignores_stale_revision`: event with other id ignored; same id updates `liveDetail.transcript`/rendered text; revision lower than current ignored; no `/status` polling.
  - `test_transcript_job_event_updates_transcript_state_and_refresh_controls`.
  - `test_paused_ws_ack_does_not_call_summarize_live`: inspect/execute `startLiveRecording` handlers message `paused` branch; server pipeline owns note trigger; UI still sets livePaused/liveGatePending false and renders controls.
  - `test_note_actions_disabled_while_recording_in_both_background_modes`: `renderLiveControls` disables Update/Rebuild whenever `liveRecording`; paused enables when transcript job not active. Keep existing gate/pending tests updated.
  - `test_open_raw_edit_is_not_clobbered_by_transcript_sse`: set `liveEditingSegmentId`/raw edit DOM, call `onLiveTranscriptUpdated`, assert textarea remains and `#live-segments` untouched (SSE handler only renders transcript pane).
  - Update existing JS tests pinned to old live note UI/autosummary text where needed.

- [ ] **Step 2: Verify RED** with `python3 -m unittest tests.test_live_transcript tests.test_live_notes -v`.

- [ ] **Step 3: Implement dashboard changes.**

  HTML: inside Transcription pane put `<div id="live-reconstructed-transcript" class="live-reconstructed-transcript"><div class="empty">No reconstructed speech yet.</div></div>`, `<div id="live-transcript-state" class="live-transcript-state"></div>`, then `<details id="live-raw-segments"><summary>Raw ASR segments (<span id="live-raw-count">0</span>)</summary><div id="live-segments" class="live-panel-scroll">...</div></details>` (keep existing IDs/actions). Add CSS `white-space: pre-wrap; overflow-wrap: anywhere; font-size: .9rem;` and padding/scroll suitable for primary pane.

  JS: declare `liveTranscriptJob = null`. In `openLiveTranscription` success set `liveDetail.transcript = detail.transcript || {text:"",revision:0,...}` and `liveTranscriptJob = detail.transcriptJob || null`; call `renderLiveTranscript()` in `renderLiveWorkspace`/render path. `renderLiveTranscript()` reads `liveDetail.transcript.text`, sets `textContent` (or escHtml + pre-wrap), updates `#live-transcript-state` from transcript job status (`Reconstructing speech…`, error message, else empty/updated status maybe). `renderLiveSegments()` also updates `#live-raw-count` summary count. `onLiveTranscriptUpdated` checks data.transcriptionId === activeLiveTranscriptionId, `liveDetail`, and revision > current; sets `liveDetail.transcript` and calls `renderLiveTranscript()`; updates sessions/list maybe not needed. `onLiveTranscriptJob` same active-id check; stores job and renders state/controls. Add SSE listeners in `initSSE`. Update `startLiveRecording` message branch `paused`: set `liveGatePending=false`, `livePaused=true`, render controls, do NOT call `summarizeLive()`. Update `renderLiveControls` disable update/rebuild whenever `liveRecording` (remove background-mode exception for recording-time note updates), include transcript job active guard for update/rebuild while paused if desired consistent with server. Preserve all stale-selection/socket/gate guards from prior stop fixes.

- [ ] **Step 4: Verify GREEN and commit.**

  Run focused tests; py_compile if Python tests edited. Commit: `git add ... && git commit -m "feat(live): show reconstructed transcript in dashboard"`

---

### Task 7: Documentation, config wording, focused-suite wiring, and verification

**Files:**
- Modify: `AGENTS.md` (Live Notes hard-rules paragraph; focused test command includes `tests.test_live_transcript`)
- Modify: `docs/live-notes.md` (data model/reconstructed fields, background mode/continuous pipeline, pause-triggered note update, UI, SSE/API, tests/contracts)
- Modify: `docs/features.md` (Live Notes feature contract references if present)
- Modify: `docs/focused-tests.md` (new suite account)
- Modify: `docs/critical-config.md` (background flag meaning)
- Modify: `.env.example` and `docker-compose.yml` comments for `MEM_LIVE_BACKGROUND_SUMMARIZE` / `MEM_LIVE_CONTINUOUS_DEBOUNCE_MS` semantics (variables unchanged)
- Test: existing `tests.test_docs_trees.py` if doc trees referenced; `tests.test_live_transcript`, `tests.test_live_notes`, `tests.test_mobile_layout`, full focused suite.

**Interfaces:**
- Consumes: all previous tasks.
- Produces: accurate durable docs and test-suite registration.

- [ ] **Step 1: Update docs and config comments.**

  Replace statements that background mode continuously updates the note with the new contract: during recording reconstruct transcript (`live_transcript_updated`/`live_transcript_job`), no recording-time note updates; pause/stop triggers reconstruct-then-incremental-note in background; flag off defers reconstruction to pause then note; raw segments collapsible/uneditable by reconstructor; blocks schema/revisions/dirty marker `reconstructedRevision=0`/`notedRevision` rule; pause/raw edit/manual action guards; stale/migration rules; new SSE/API fields; tests and E2E expectations. Update `AGENTS.md` focused test command to include `tests.test_live_transcript` and `docs/focused-tests.md` suite account. Keep `MEM_LIVE_BACKGROUND_SUMMARIZE`/`MEM_LIVE_CONTINUOUS_DEBOUNCE_MS` names; change only comments/docs where they promise continuous note updates. Run grep across docs/AGENTS/README/compose/env for stale "continuous note"/"background summar" claims and update relevant ones.

- [ ] **Step 2: Run targeted and full verification.**

  Run:
  - `cd /data/opt/mem-mcp/mem-mcp && python3 -m unittest -v tests.test_live_transcript tests.test_live_notes tests.test_mobile_layout tests.test_env_wiring tests.test_docs_trees`
  - Full focused suite command from `AGENTS.md` including `tests.test_live_transcript` (31+ suites).
  - `python3 -m py_compile` on touched Python files.
  - `git -c core.whitespace=cr-at-eol diff --check`.
  Expected: all pass; no DB driver imports in new/changed test helper paths.

- [ ] **Step 3: Commit.**

  `git add ... && git commit -m "docs(live): document reconstructed live transcript pipeline"`

---

## Post-deploy E2E verification (after ops deploys the branch)

Adapt `/tmp/opencode/live-e2e/run_log.py` (not a tracked repo file) to expect:
- During the 182.656 s sample: reconstructed transcript updates over `live_transcript_updated` and covers all 8 ASR batches including final tail; **zero** `live_note_job`/`live_note_updated` events and no note while recording.
- On Stop/Pause: server automatically triggers reconstruction completion then exactly one incremental background note job; note updates via `live_note_updated`; UI settles on paused state and cleans up disposable recording.
- Verify a second pause/resume cycle keeps transcript continuity and updates note incrementally from new blocks only; optionally verify background-mode-off pause reconstructs before note.

Run after deploy:
`/tmp/opencode/live-e2e/rerun_after_deploy.sh` (update script artifacts/expectations first; never print session/token secrets).
