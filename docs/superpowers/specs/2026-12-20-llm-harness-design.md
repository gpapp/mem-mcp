# LLM harness design

Date: 2026-12-20
Status: proposed

## Why

Every LLM caller in the app builds its own messages, passes its own history and
handles its own tool rounds. The only real multi-turn loop lives in
`_call_live_llm` (`api/live_manager.py`), and it is private to live notes. Two
consequences:

- Tool handling is inconsistent. A model that asks for a tool where the caller
  did not wire one gets its request silently treated as text. Production showed
  exactly that: with no tools offered, the model answered
  `{"name":"load_note_template","arguments":{}}` (44 chars) and the note job
  failed with "the model answer had no note text".
- The live-note loop rewrites the **first user message** after a tool round
  (`refresh_prompt`). The server caches on the exact prompt prefix, so that
  rewrite throws the KV cache away precisely when the next round re-sends the
  largest prompt.
- Nothing ties one conversation's LLM calls and tool rounds together in the
  logs; they can only be guessed at from labels and timestamps.

## What we want

One generic harness, instantiated per call, that owns one conversation: its
messages, the tools it may use, the multi-turn loop, the prefix, and its
logging. Every LLM call in the app goes through it.

## Goals

- `LLMCall` in `core/llm_harness.py`, dependency-light (stdlib plus
  `core.common`), constructing with: model, base_url, system prompt, initial
  user prompt, allowed `tools`, `run_tool`, `parse`, `response_format`,
  `num_predict`, `options`, optional `history_seed`, `label`, and a round cap.
- `await call.run()` drives `get_llm_response(..., return_message=True)` until
  the model answers without tool calls (or the round cap is hit), appending
  each assistant `tool_calls` message and each tool result in order, and
  returning the final text plus the message list.
- **The prefix is invariable**: the harness never rewrites an earlier message.
  State refreshed by a tool round is appended as a new user message, not
  substituted into the first one.
- `conversation_id = uuid4()` at construction; every LLM call log line and
  every tool-round log line carries it, so one conversation is greppable end to
  end. Tool rounds log the tool name, arguments, response size and a capped
  body (the existing `_log_tool` format, plus the id).
- Live notes migrate first: the loop inside `_call_live_llm` becomes the
  harness; the priority gate's cancel hook stays registered around each call
  and cleared in `finally`.
- Afterwards the remaining call sites migrate one module at a time; a call
  with no tools is simply a single-round harness call.

## Non-goals

- Replacing `get_llm_response`: it stays the single transport choke point
  (providers, timeouts, embeddings are untouched).
- Changing prompts, model roles, providers or the retry policy.
- Migrating every call site in this change.

## Anti-goals

- A harness that rewrites an earlier message mid-conversation.
- Dropping a tool call the model made: it is honored or it is reported.
- Log lines that cannot be correlated across one conversation.

## Constraints

- Audio priority is absolute: no harness work while a recording socket is
  open, and the cancel hook stays per call, cleared in `finally`.
- The deployment runs llama.cpp behind llama-swap, which reuses a KV prefix
  only when the request prefix is byte-identical.
- The codebase supports Python 3.11 and 3.14 (`from __future__ import
  annotations` where already used).
- Tests stay dependency-light: fake transports, no DB, no network.

## Approaches

- **A. New `core/llm_harness.py` (chosen).** A class that wraps
  `get_llm_response`, owns the conversation and the tool loop. Call sites
  migrate one at a time; old helpers coexist during migration.
- **B. Grow it inside `core/common.py`.** Fewer files, but `common.py` is the
  transport and utility dump; a conversation owner is a different concern and
  would bloat the module every caller imports.
- **C. Generalize `_call_live_llm` in place.** Least disruption to live notes,
  but it carries live-note specifics (job dict, priority gate, prompt refresh)
  and the prefix-breaking refresh semantics, which the harness must not
  inherit.

A was picked: the cleanest home, with the migration risk paid one module at a
time.

## Decided by the human partner

- Generic harness for LLM calls, instantiated per call.
- Allowed tools are passed to it.
- Used whenever any LLM calls are made.
- It maintains the conversation context.
- It exploits the KV cache: the prefix stays invariable across tool calls and
  results.
- It supports multi-turn tool calls.
- It logs all tool calls and LLM calls, with a generated UUID per conversation
  so the logs correlate.

## Calls I made (the controller)

- Migration is incremental, live notes first, then extraction, rewrite and the
  brief/other call sites - each module its own tested step.
- Refreshed state is appended, never substituted (the prefix rule).
- The conversation id is carried into `get_llm_response`'s existing `llm_stats`
  line (an optional parameter) rather than logged as a second line, so one call
  still produces one stats line.
- The round cap defaults to `LIVE_TOOL_ROUNDS` for live notes and is a
  constructor argument elsewhere.

## What is left to the builder

- The exact class API (names, argument order, defaults) and whether `run()`
  returns a small result object instead of a tuple.
- The migration order of the non-live call sites and the tests each needs.
- How `refresh_prompt` callers adapt: the refreshed prompt is appended as a new
  user message, and its text should say it supersedes the earlier prompt.
- Whether the harness or the caller owns the retry-on-unparseable-answer hop
  (`get_extraction_response`'s degenerate retry).
