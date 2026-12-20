# Live-note progress: phases and tool calls in the job banner

**Date:** 2026-12-20
**Status:** proposed
**Size:** small

## Intent

A live-note update or rebuild can run for minutes across several windows and a
template-selection pass, but the banner only says "window X/Y" - and when the
model calls a tool the screen shows nothing at all. The person recording should
be able to see what the job is doing right now: which phase it is in and which
tool call it is executing. The same harness hook is useful to any LLM caller
(the brief's lookup rounds included), but only the live-note job consumes it in
this change.

## Goals

- Render the job's existing `phase` field in the banner with a human label.
- Show the latest tool call (tool name plus compact arguments) and a running
  count while a note job runs, for automatic updates and manual rebuilds.
- Deliver it over the existing `live_note_job` SSE event - no new event type,
  no polling.
- Add a generic `on_tool(name, args, result)` callback to `LLMCall`, called from
  its single tool choke point.

## Non-goals

- Per-tool timing, tool results in the UI, or a scrollback of past calls.
- Any change to the brief's modal or its phase display.
- Persisting tool progress; it is job state, gone when the job ends.

## Constraints

- `live_manager` publishes job state through `_announce`/`_set_job`; the
  dashboard renders it in `renderLiveJob` from `liveJob`.
- `llm_harness._run_tool_call` is the only place a tool executes; the invalid
  JSON argument path returns early, so a callback beside each `_log_tool` call
  covers every executed call.
- A callback must never break a tool round: exceptions from it are logged and
  swallowed in the harness.
- Tests are dependency-light; the dashboard is pinned as source text in
  `tests/test_briefing.py`, the harness in `tests/test_llm_harness.py`.

## Approaches

- **A. Harness-level callback (chosen).** `LLMCall` gains `on_tool`, invoked
  beside `_log_tool`. One choke point, works for every caller, easy to test
  without a web layer.
- **B. Wrap `run_tool` in `live_manager`.** Narrower, but duplicates harness
  ownership and must be repeated at both call sites; the brief could not
  reuse it.
- **C. Render the phase only.** Cheap, but shows nothing about tool calls,
  which is what was asked for.

## Design

- `LLMCall(..., on_tool=None)`. In `_run_tool_call`, wherever a tool result is
  logged (the normal path and the invalid-arguments path), call
  `self._notify_tool(name, args, result)` after `_log_tool`; `_notify_tool`
  invokes the callback inside `try/except Exception`, logging a warning on
  failure. `reset()` and the conversation id are unaffected.
- `live_manager` job dict gains `tool` (the latest call rendered as
  `"<name> <compact-args>"`, or `None`) and `toolCalls` (an integer).
  `_job_public` carries both. The note-window `LLMCall`s in `_call_live_llm`
  (and the template-selection pass) pass an `on_tool` that updates the job and
  announces it through `_announce`. The tool field is cleared when the job
  advances to the next window, so it always describes the current window.
- Arguments are rendered compactly (JSON, truncated) so the banner stays one
  line; the tool name alone is shown when there are no arguments.
- Dashboard `renderLiveJob` shows a friendly phase label (a small map, falling
  back to the raw phase) and, when `liveJob.tool` is set, a second line
  `🔧 <tool>` with the call count.

## Testing

- Harness: `on_tool` receives name/args/result once per executed call, also for
  a failing tool and for invalid JSON arguments; a raising callback does not
  change the tool result or stop the round.
- Live job payload: `_job_public` includes `tool`/`toolCalls`; a tool callback
  updates the job and the field clears on the next window.
- Dashboard source pins: the banner renders the phase label and the tool line.

## Left to the builder

Exact label strings, argument truncation length, and whether the
template-selection pass reports its `load_note_template` call.
