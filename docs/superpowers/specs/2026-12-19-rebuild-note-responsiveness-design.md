# Rebuild Note Responsiveness Design

**Date:** 2026-12-19
**Status:** awaiting approval
**Related:** `2026-12-19-rebuild-note-single-pass-design.md` (the correctness fix this builds on)

## Intent

A rebuild of a long note still takes minutes even after the single-pass change:
the work is now 1-3 note windows instead of one call per block, but each window
is a full large-model call (measured p50 ~47 s, p90 ~93 s, max 254 s). This
design removes avoidable calls and makes the wait legible. It does not chase
raw model speed.

## What the code does today (recon)

- Every note window carries the note tools (`lookup_fact`, `get_note_block`,
  `replace_note_block`, `append_note_block`) plus `load_note_template`, and each
  tool round re-sends the whole prompt through `_turns`. Template selection
  already runs in its own pass before the window loop, so the window-level
  template tool is redundant on a rebuild.
- The chat path has no streaming at all (`stream: False` in both provider
  branches); the note panel updates only when a window commits
  (`live_note_updated`), and `live_note_job` already carries job state to the
  dashboard.
- The prompt prefix is already cache-friendly: the system prompt is computed
  once per job and identical across windows, tools are a separate request
  field, and a rebuild carries no history.
- A rebuild always processes every block; `notedRevision == modifiedRevision`
  is the existing "up to date" test used by incremental selection, and nothing
  consults it for a rebuild. `num_predict` for a note window is derived purely
  from the context budget.

## Goals

1. A rebuild makes no tool rounds.
2. The user sees rebuild progress while waiting.
3. The prompt-prefix cache stays intact, guarded by a test.
4. An "up to date" rebuild returns immediately unless forced, and rebuild
   answers are capped at the size a note can actually reach.

## Non-goals

- Token-level streaming of note text (a much larger change across both
  providers, `_call_live_llm`, SSE throttling and dashboard rendering).
- Incremental note behaviour: unchanged in every part.
- Raw model/inference speed; hardware is out of scope.

## Approaches considered

1. **Tools during rebuild** - (A) no tools on rebuild windows; (B) tools only
   on the last window; (C) keep tools, cap to one round. Chosen: **A**. A
   rebuild is a full rewrite whose prompt already lists candidate and
   referenced facts by id, and template selection runs in its own pass first;
   A is the only option with zero re-prefills and uniform behaviour. Accepted
   cost: no mid-rebuild fact-body lookups or block patching.
2. **Streaming** - (A) progress events only; (B) token streaming; (C) both.
   Chosen: **A**. It reuses the existing `live_note_job` channel and dashboard
   handler for most of the perceived win at a fraction of B's cost.
3. **Prefix cache** - (A) pin the stable prefix with a test and a comment;
   (B) document only. Chosen: **A** - the recon shows the prefix is already
   stable, so the work is making sure it stays that way.
4. **Unchanged rebuilds and output cap** - (A) skip when up to date with a
   force path; (B) cap `num_predict`. Chosen: **A + B**. A saves minutes on
   accidental clicks; B bounds the worst case at no behavioural cost.

## Decisions in detail

### 1. No tools on rebuild windows

In `_refresh_note`, when `rebuilding` (`job["mode"] == "all"`), the window call
passes no tools, no `run_tool` and no `refresh_prompt`. The pre-loop template
selection pass and the post-window `DEFAULT_NOTE_TEMPLATE` fallback are
unchanged. Incremental windows keep every tool exactly as today.

### 2. Progress events

The existing `live_note_job` event payload gains progress fields (window index,
window count, elapsed seconds) published at window start and window end, and
the dashboard's job handler renders them as a progress line ("window 2/3,
45 s"). No new event type; `live_note_updated` keeps its current meaning. Exact
field names are pinned by the plan. Publishing must be cheap (no per-token
traffic) and must never block the job.

### 3. Pinned prefix

A test asserts the system message and the tools JSON are byte-identical across
rebuild windows (and that history is empty after the first). A comment in
`_refresh_note` records why: identical prefix lets the server reuse its KV
cache. Combining with decision 1: tools are either present on all windows
(incremental) or none (rebuild) - never mixed within a job.

### 4. Skip when up to date, and cap the answer

- When a rebuild is requested and a note exists and every live block has
  `notedRevision == modifiedRevision`, the job returns immediately with a
  clear "already up to date" result instead of calling the model. The
  reprocess route and the dashboard button gain a `force` path so a deliberate
  regenerate is still one more click (the button re-posts with force after the
  up-to-date response).
- For rebuild windows, `num_predict` is capped at what a maximal note needs:
  `LIVE_NOTE_MAX_CHARS` converted at `LIVE_PROMPT_CHARS_PER_TOKEN` plus the
  `LIVE_MIN_NUM_PREDICT` margin, never above the context-derived budget. The
  exact expression is pinned by the plan.

## Constraints

- Audio priority stays absolute; no work while `LIVE_GATE.is_recording`.
- Incremental note jobs are behaviourally unchanged (tools, history,
  per-window repair, progress fields may appear but must not change work done).
- No change to the note JSON contract, the note tools themselves, or the
  template catalog.
- `num_ctx` stays caller-side in `live_manager`.
- The note call keeps `LARGE_MODEL`/`LARGE_LLM_URL`.

## Left to the builder

- Exact SSE field names and the throttling rule for progress publishing.
- The exact `num_predict` cap expression and where it is applied.
- How the `force` flag travels (route body field) and the dashboard's second
  click flow.
- Test placement: pure helpers in `tests.test_live_notes`, job behaviour in
  `tests.test_live_transcript`.

## Related follow-ups (not in this design)

The whole-branch review of the single-pass work left two Important items
open: an escape-unaware `_sanitize_json_escapes` that can reject previously
valid JSON (e.g. a Windows path `C:\\Users`), and the tools schema not being
counted in the token budget. The first is a small regression fix that could
ride along with this plan if desired.
