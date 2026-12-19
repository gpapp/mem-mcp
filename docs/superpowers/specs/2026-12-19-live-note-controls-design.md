# Live Controls: Update Now and Rebuild Note Design

- Date: 2026-12-19
- Status: Proposed — awaiting approval
- Scope: mem-mcp live notes controls (`Update now`, `Rebuild note`, raw-segment edits)

## Intent and why

The three live controls should mean what the user expects when they press them:

1. **While recording:** raw ASR segments become the live transcript. Works today.
2. **Pause & summarise / Stop:** transcription stops, the note is updated with the new
   transcript items, and note tools may be used. Works today.
3. **Update now:** regenerate the transcript from the raw segments, then update the note.
   Today it only runs the note update over not-yet-noted blocks; it never regenerates the
   transcript.
4. **Rebuild note:** rebuild the entire note from all reconstructed blocks. Today it does
   rebuild from all blocks, but the note pipeline resolves to the small model even though
   the large model is the documented live-note synthesis model.
5. **Editing or deleting a raw segment** must regenerate the transcription it fed. Today
   the affected blocks are marked dirty and the pipeline is scheduled only when the
   transcription is `paused`; other non-recording states leave the dirty work pending.

All note updates use the large model (user decision). Transcript reconstruction stays on
the small model.

## Goals

- `Update now` = full transcript regeneration from every raw segment, followed by the
  existing incremental note update.
- `Rebuild note` = note-only rebuild from all reconstructed blocks, untouched transcript,
  large model.
- Every note LLM call uses `MEM_LARGE_MODEL` / `MEM_LARGE_LLM_URL`; reconstruction keeps
  `MEM_SMALL_MODEL` / `MEM_SMALL_LLM_URL`.
- A raw-segment edit or delete regenerates the affected transcription whenever no
  recording is active.
- Audio priority stays absolute: no regeneration or note work while the microphone is
  open.
- Keep SSE-driven state, revision guards, the existing job statuses, and the focused
  test discipline.

## Non-goals

- No change to the reconstruction prompt, windowing, or block model.
- No change to the note prompt, tools, templates, references, or note `Fact` model.
- No change to the ASR socket, audio conditioning, or the raw segment schema.
- No note updates while recording.

## Approaches considered

### Chosen: force-dirty, then reuse the existing pipeline

`Update now` marks every raw segment as needing reconstruction and starts the same
reconstruct-then-note pipeline the pause uses. This reuses the revision guards, job
status, SSE events, and note tools; the only new backend piece is the force-dirty step
and a thin endpoint. Manual transcript edits are replaced by the regeneration (agreed).

### Rejected: dedicated regenerate job that wipes the transcript

Clear semantics, but it duplicates the job machinery and would drift from the pause path:
two ways to reconstruct the same thing that must stay in sync.

### Rejected: a mode flag on the pause pipeline

Minimal new code, but it makes the pause path carry a second responsibility and blurs
"stop the recording" with "redo the transcript".

## Design

### Update now

- New `db_mark_all_segments_dirty(transcription_id, user_id)`: reset
  `reconstructedRevision = 0` on every raw segment with non-empty text and return the
  count.
- New `POST /api/live/transcriptions/{id}/regenerate`:
  - refuses while recording (`RecordingActiveError` -> 409, same reason strings as the
    other jobs);
  - marks all segments dirty;
  - schedules `schedule_note_pipeline(id, user, "unconsumed")`, which already
    reconstructs dirty speech and then runs the incremental note update;
  - returns 202 with the current job status (or a queued payload).
- The dashboard's `Update now` button calls the new endpoint with the existing gate and
  409 handling. The `Pause & summarise` fallback when already paused keeps calling the
  note-update endpoint (`/summarize`), because "summarise" there means the note.

### Rebuild note

- Unchanged UI and endpoint (`/reprocess`, `mode: "all"`).
- `_call_live_llm` at the note-generation call sites passes
  `model=LARGE_MODEL, base_url=LARGE_LLM_URL` for every note update, incremental and
  rebuild alike.
- The log and error messages name the actually resolved model instead of hard-coded
  `LARGE_MODEL`, so a future mismatch is visible in the log.

### Raw segment edit / delete

- In the PATCH and DELETE segment endpoints, when the invalidation reports dirty blocks
  and no recording is active, schedule the reconstruct-then-note pipeline regardless of
  the transcription status (today only `paused` schedules it). While recording the dirty
  flag is picked up by the continuous job or the pause pipeline, as today.

## What is left to the builder

- Exact endpoint response shape and SSE event reuse for the regenerate start.
- Whether the regenerate request should return the transcript job public status or a
  queued note-job-shaped payload; match whatever the panel already polls.
- Test placement per `docs/focused-tests.md`; the call sites (button -> endpoint, mode ->
  model) must be pinned, not just the helpers.
- Documentation wording in `docs/live-notes.md` and `docs/critical-config.md`.
